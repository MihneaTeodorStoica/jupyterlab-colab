"""Standard-library file service loaded in a private module on the managed kernel."""

import asyncio
import base64
import ctypes
from contextlib import contextmanager, suppress
import hashlib
import importlib
import os
from pathlib import Path
import stat
import struct
import sys
import uuid

CHUNK = 1024 * 1024
_DIRECTORY = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
_FILE = os.O_NOFOLLOW | os.O_NONBLOCK
_MARKER = '.colab-generation'


def excluded(name):
    name = name.lower()
    return (name.startswith('.') or name.endswith(('.ipynb', '.pem', '.key', '.p12', '.pfx'))
            or name in {'credentials.json', 'google-credentials.json', 'application_default_credentials.json',
                        'id_rsa', 'id_ed25519', 'id_dsa', 'id_ecdsa'}
            or name.startswith(('service-account', 'service_account')) and name.endswith('.json'))


def parts(name):
    result = name.split('/')
    if '\\' in name or '\0' in name or any(not p or excluded(p) for p in result):
        raise ValueError('Unsafe file name')
    return result


def stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def directory(anchor, paths, create=False):
    fd = os.dup(anchor)
    try:
        for component in paths:
            if component in ('', '.', '..'):
                raise ValueError('Unsafe directory component')
            if create:
                with suppress(FileExistsError):
                    os.mkdir(component, 0o700, dir_fd=fd)
            child = os.open(component, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def regular(parent, name, flags=os.O_RDONLY):
    fd = os.open(name, flags | _FILE, 0o600, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('Expected a singly linked regular file')
        yield fd, info
    finally:
        os.close(fd)


def checked(fd, info):
    if stamp(os.fstat(fd)) != stamp(info):
        raise ValueError('File changed during IO')


def blocks(fd):
    while chunk := os.read(fd, CHUNK):
        yield chunk


class Watch:
    # Linux inotify: close-write, moved-from/to, create, delete, delete-self, move-self, attrib.
    mask = 0x008 | 0x040 | 0x080 | 0x100 | 0x200 | 0x400 | 0x800 | 0x004
    event = struct.Struct('iIII')

    def __init__(self):
        self.paths = {}
        self.fd = -1
        self.dirty = set()
        try:
            self.lib = ctypes.CDLL(None, use_errno=True)
            self.fd = self.lib.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        except (OSError, AttributeError):
            self.fd = -1

    def add(self, fd, path):
        if self.fd < 0:
            return
        wd = self.lib.inotify_add_watch(self.fd, f'/proc/self/fd/{fd}'.encode(), self.mask)
        if wd < 0:
            self.dirty = None
            self.failed = True
        else:
            self.paths[wd] = path

    def drain(self):
        while self.fd >= 0:
            try:
                raw = os.read(self.fd, 65536)
            except BlockingIOError:
                break
            if not raw:
                break
            start = 0
            while start < len(raw):
                wd, mask, _, size = self.event.unpack_from(raw, start)
                start += self.event.size
                name = os.fsdecode(raw[start:start + size].split(b'\0', 1)[0])
                start += size
                if mask & 0x8000:  # IN_IGNORED
                    self.paths.pop(wd, None)
                elif mask & (0x4000 | 0x2000 | 0x800) or wd not in self.paths:
                    self.dirty = None  # Overflow, unmount or moved directory.
                elif name and not excluded(name) and self.dirty is not None:
                    parent = self.paths[wd]
                    self.dirty.add(f'{parent}/{name}' if parent else name)
                    if len(self.dirty) > 4096:
                        self.dirty = None

    def take(self):
        self.drain()
        dirty, self.dirty = self.dirty, set()
        if self.fd < 0 or getattr(self, 'failed', False) or dirty is None:
            return None
        return list(dirty)

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


class Mirror:
    def __init__(self, root):
        self.root = Path(root)
        if not self.root.is_absolute() or self.root == Path('/'):
            raise ValueError('Invalid mirror root')
        anchor = os.open('/', _DIRECTORY)
        try:
            with directory(anchor, self.root.parts[1:-1]) as parent:
                with suppress(FileExistsError):
                    os.mkdir(self.root.name, 0o700, dir_fd=parent)
                self.fd = os.open(self.root.name, _DIRECTORY, dir_fd=parent)
        finally:
            os.close(anchor)
        try:
            with suppress(FileExistsError):
                with regular(self.fd, _MARKER, os.O_CREAT | os.O_EXCL | os.O_WRONLY) as (fd, _):
                    os.write(fd, uuid.uuid4().hex.encode())
            self.generation = self.marker()
        except (OSError, ValueError):
            os.close(self.fd)
            raise
        self.watch = Watch()
        self.watch.add(self.fd, '')
        self.cache = {}
        self.loop = self.comm = self.timer = None

    def marker(self):
        with regular(self.fd, _MARKER) as (fd, _):
            return uuid.UUID(hex=os.read(fd, 33).decode('ascii')).hex

    def check_root(self):
        if (not os.path.samestat(os.fstat(self.fd), self.root.stat(follow_symlinks=False))
                or self.generation != self.marker()):
            raise ValueError('Mirror generation changed')

    def call(self, operation, *args):
        if operation not in {'enter', 'snapshot', 'mkdir', 'delete', 'append', 'read', 'publish',
                             'verify', 'discard', 'blocks', 'reuse', 'resume', 'listen', 'barrier', 'close'}:
            raise ValueError('Invalid operation')
        if operation != 'close':
            self.check_root()
        return getattr(self, operation)(*args)

    def enter(self, name):
        if name is not None:
            with directory(self.fd, parts(name) if name else (), create=True) as target:
                os.fchdir(target)
        return self.generation

    def digest(self, parent, leaf):
        try:
            with regular(parent, leaf) as (fd, info):
                key = stamp(info)
                if key not in self.cache:
                    sha = hashlib.sha256()
                    for block in blocks(fd):
                        sha.update(block)
                    checked(fd, info)
                    self.cache[key] = sha.hexdigest()
                return self.cache[key]
        except FileNotFoundError:
            return None

    def snapshot(self, dirty=None):
        result = {}
        recent = {}

        def visit(parent, name, path):
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                result[path] = 'dir'
                with directory(parent, [name]) as child:
                    scan(child, path)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                digest = self.digest(parent, name)
                if digest is None or stamp(info) != stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)):
                    raise ValueError('File changed during scan')
                result[path] = recent[stamp(info)] = digest
            else:
                raise ValueError('Unsafe mirror entry')

        def scan(parent, prefix):
            self.watch.add(parent, prefix)
            for name in os.listdir(parent):
                if not excluded(name):
                    visit(parent, name, f'{prefix}/{name}' if prefix else name)

        if dirty is None:
            # dup() can retain the previous directory stream's cached listing.
            root = os.open('.', _DIRECTORY, dir_fd=self.fd)
            try:
                scan(root, '')
            finally:
                os.close(root)
            self.cache = recent
        else:
            for name in dirty:
                path = parts(name)
                try:
                    with directory(self.fd, path[:-1]) as parent:
                        visit(parent, path[-1], name)
                except FileNotFoundError:
                    continue
        return result

    def mkdir(self, name):
        path = parts(name)
        with directory(self.fd, path[:-1]) as parent:
            os.mkdir(path[-1], 0o700, dir_fd=parent)
            with directory(parent, [path[-1]]) as child:
                self.watch.add(child, name)

    def stage(self, transfer):
        if uuid.UUID(hex=transfer).hex != transfer:
            raise ValueError('Invalid transfer ID')
        return '.colab-transfer-' + transfer

    def resume(self, transfer):
        try:
            with regular(self.fd, self.stage(transfer)) as (fd, info):
                values = [hashlib.sha256(data).hexdigest() for data in blocks(fd)]
                checked(fd, info)
                return values
        except FileNotFoundError:
            return []

    def discard(self, transfer):
        with suppress(FileNotFoundError):
            os.unlink(self.stage(transfer), dir_fd=self.fd)

    def append(self, transfer, offset, data):
        if isinstance(data, str):
            data = base64.b64decode(data, validate=True)
        if not 0 <= len(data) <= CHUNK or offset < 0:
            raise ValueError('Invalid block')
        with regular(self.fd, self.stage(transfer), os.O_CREAT | os.O_APPEND | os.O_WRONLY) as (fd, info):
            if info.st_size != offset or os.write(fd, data) != len(data):
                raise ValueError('Unexpected block offset')
        return offset + len(data)

    def publish(self, transfer, name, old, digest):
        stage = self.stage(transfer)
        if self.digest(self.fd, stage) != digest:
            raise ValueError('Invalid uploaded bytes')
        path = parts(name)
        with directory(self.fd, path[:-1]) as parent:
            if self.digest(parent, path[-1]) != old:
                raise ValueError('Destination changed')
            if old is None:
                os.link(stage, path[-1], src_dir_fd=self.fd, dst_dir_fd=parent, follow_symlinks=False)
                os.unlink(stage, dir_fd=self.fd)
            else:
                os.replace(stage, path[-1], src_dir_fd=self.fd, dst_dir_fd=parent)
        importlib.invalidate_caches()

    def blocks(self, name, expected):
        path = parts(name)
        sha = hashlib.sha256()
        result = []
        with directory(self.fd, path[:-1]) as parent, regular(parent, path[-1]) as (fd, info):
            for data in blocks(fd):
                sha.update(data)
                result.append(hashlib.sha256(data).hexdigest())
            checked(fd, info)
        if sha.hexdigest() != expected:
            raise ValueError('Source changed')
        return result

    def read(self, name, offset, binary=False):
        path = parts(name)
        with directory(self.fd, path[:-1]) as parent, regular(parent, path[-1]) as (fd, info):
            data = os.pread(fd, CHUNK, offset)
            checked(fd, info)
        return data if binary else base64.b64encode(data).decode('ascii')

    def reuse(self, transfer, offset, name, source, digest):
        data = self.read(name, source, True)
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError('Source block changed')
        self.append(transfer, offset, data)
        return len(data)

    def verify(self, name, digest):
        path = parts(name)
        with directory(self.fd, path[:-1]) as parent:
            if self.digest(parent, path[-1]) != digest:
                raise ValueError('Source changed during download')

    def delete(self, name, old):
        path = parts(name)
        with directory(self.fd, path[:-1]) as parent:
            if old == 'dir':
                os.rmdir(path[-1], dir_fd=parent)
            elif self.digest(parent, path[-1]) == old:
                os.unlink(path[-1], dir_fd=parent)
            else:
                raise ValueError('Destination changed')
        importlib.invalidate_caches()

    def barrier(self):
        return self.watch.take()

    def listen(self, target):
        try:
            # IPython removes its temporary builtins before evaluating user_expressions.
            self.manager = sys.modules['IPython'].get_ipython().kernel.comm_manager
        except (KeyError, AttributeError):
            return False
        self.target = target
        self.manager.register_target(target, self.open_comm)
        return True

    def open_comm(self, comm, message):
        self.comm = comm
        comm.on_msg(self.receive)
        comm.on_close(lambda msg: self.close())
        self.loop = asyncio.get_running_loop()
        if self.watch.fd >= 0:
            self.loop.add_reader(self.watch.fd, self.changed)
        comm.send(data={'ready': True}, buffers=[b'colab'])

    def changed(self, *_):
        self.watch.drain()
        if self.timer is None and (self.watch.dirty is None or self.watch.dirty):
            self.timer = self.loop.call_later(.15, self.announce)

    def announce(self):
        self.timer = None
        paths = self.watch.take()
        if self.comm and (paths is None or paths):
            self.comm.send(data={'dirty': paths})

    def receive(self, message):
        request = message['content']['data']
        answer = {'id': request['id']}
        op, args = request['op'], request['args']
        buffers = []
        try:
            if op == 'read':
                buffers = [self.call(op, *args, True)]
                answer['value'] = args[1]
            elif op == 'append':
                data, = message['buffers']
                answer['value'] = self.call(op, *args, data)
            else:
                answer['value'] = self.call(op, *args)
        except (OSError, ValueError, TypeError, KeyError):
            answer['error'] = 'File operation failed'
        self.comm.send(data=answer, buffers=buffers)

    def close(self):
        if self.fd < 0:
            return
        if self.timer:
            self.timer.cancel()
        if self.loop and self.watch.fd >= 0:
            self.loop.remove_reader(self.watch.fd)
        if hasattr(self, 'target'):
            self.manager.unregister_target(self.target)
        self.watch.close()
        os.close(self.fd)
        self.fd = -1
