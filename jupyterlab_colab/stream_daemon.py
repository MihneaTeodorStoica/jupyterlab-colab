"""Remote FUSE process; versioned read cache and synchronous write-through."""

from collections import OrderedDict
import errno
import json
import os
import socket
import stat
import sys
import time

# Only the managed VM needs mfusepy; the client and cache are independently testable.
MAX = 1024 * 1024
HEADER = 512 * 1024
BLOCK = 256 * 1024
CACHE_BYTES = 64 * 1024 * 1024
VALIDATE_SECONDS = .25


class ProtocolError(OSError):
    pass


class Client:
    def __init__(self, sock):
        self.sock = sock
        self.reader = sock.makefile('rb')
        self.broken = False

    def request(self, op, *args, payload=b''):
        if self.broken:
            raise OSError(errno.EIO, 'Streaming channel closed; do not retry mutations')
        if len(payload) > MAX:
            raise OSError(errno.EINVAL, 'Payload too large')
        try:
            self.sock.sendall(json.dumps(dict(op=op, args=args, size=len(payload))).encode() + b'\n' + payload)
            raw = self.reader.readline(HEADER + 1)
            if not raw or len(raw) > HEADER:
                raise ValueError('Missing reply')
            reply = json.loads(raw)
            size = reply['size']
            if type(size) is not int or not 0 <= size <= MAX:
                raise ValueError('Invalid reply')
            data = self.reader.read(size)
            if len(data) != size:
                raise ValueError('Truncated reply')
            err = reply.get('error')
            if err and (type(err) is not int or not 0 < err < 4096 or data):
                raise ValueError('Invalid error')
        except (OSError, ValueError, KeyError, TypeError):
            self.broken = True
            raise ProtocolError(errno.EIO, 'Unknown operation result; do not replay writes') from None
        if err:
            raise OSError(err, os.strerror(err))
        return reply['value'], data


class BlockCache:
    def __init__(self, cap=CACHE_BYTES):
        self.cap = cap
        self.size = 0
        self.blocks = OrderedDict()

    def get(self, key):
        data = self.blocks.get(key)
        if data is not None:
            self.blocks.move_to_end(key)
        return data

    def put(self, key, data):
        if not data or len(data) > self.cap:
            return
        old = self.blocks.pop(key, b'')
        self.size -= len(old)
        self.blocks[key] = data
        self.size += len(data)
        while self.size > self.cap:
            _, old = self.blocks.popitem(last=False)
            self.size -= len(old)

    def invalidate(self, path):
        for key in list(self.blocks):
            if key[0] == path:
                self.size -= len(self.blocks.pop(key))


class Project:
    """A single-threaded FUSE-facing client. Open handles detect changed local versions."""

    def __init__(self, client, writable=False, cache_bytes=CACHE_BYTES, clock=time.monotonic):
        self.client = client
        self.writable = writable
        self.cache = BlockCache(cache_bytes)
        self.handles = {}
        self.sequence = 0
        self.clock = clock

    def stat(self, path):
        return self.client.request('stat', path)[0]

    def getattr(self, path, fh=None):
        value = self.stat(path)
        # Version is protocol metadata, not a Linux stat field.
        return {key: v for key, v in value.items() if key != 'version'}

    def readdir(self, path, fh):
        return ['.', '..', *self.client.request('list', path)[0]]

    def check_write(self, path):
        if not self.writable:
            raise OSError(errno.EROFS, 'Read-only streaming')

    def new_handle(self, path, metadata, flags):
        if len(self.handles) >= 4096:
            raise OSError(errno.EMFILE, 'Too many open handles')
        self.sequence += 1
        self.handles[self.sequence] = dict(path=path, metadata=metadata, flags=flags,
                                          checked=self.clock(), end=None)
        return self.sequence

    def open(self, path, flags):
        writing = flags & (os.O_ACCMODE | os.O_TRUNC | os.O_CREAT)
        if writing:
            self.check_write(path)
        value = self.stat(path)
        if not stat.S_ISREG(value['st_mode']):
            raise OSError(errno.EISDIR, 'Expected file')
        fh = self.new_handle(path, value, flags)
        try:
            if flags & os.O_TRUNC:
                self.truncate(path, 0, fh)
            return fh
        except Exception:
            self.handles.pop(fh, None)
            raise

    def create(self, path, mode, fi=None):
        self.check_write(path)
        if len(self.handles) >= 4096:
            raise OSError(errno.EMFILE, 'Too many open handles')
        value = self.client.request('create', path, mode & 0o7777)[0]
        self.cache.invalidate(path)
        return self.new_handle(path, value, getattr(fi, 'flags', os.O_RDWR))

    def handle(self, fh):
        if fh not in self.handles:
            raise OSError(errno.EBADF, 'Unknown handle')
        return self.handles[fh]

    def validate(self, handle):
        if self.clock() - handle['checked'] < VALIDATE_SECONDS:
            return
        current = self.stat(handle['path'])
        if current['version'] != handle['metadata']['version']:
            self.cache.invalidate(handle['path'])
            raise OSError(errno.ESTALE, 'Local file changed; reopen')
        handle['metadata'] = current
        handle['checked'] = self.clock()

    def read(self, path, size, offset, fh):
        h = self.handle(fh)
        if (h['flags'] & os.O_ACCMODE) == os.O_WRONLY:
            raise OSError(errno.EBADF, 'Write-only file')
        self.validate(h)
        path, meta = h['path'], h['metadata']
        version, length = meta['version'], meta['st_size']
        end = min(offset + size, length)
        sequential = h['end'] == offset
        data = bytearray()
        try:
            while offset < end:
                base = offset // BLOCK * BLOCK
                key = (path, version, base)
                chunk = self.cache.get(key)
                if chunk is None:
                    # Cold/random reads fetch one block; sequential reads fetch up to four.
                    desired = min(MAX, max(BLOCK, ((end - base + BLOCK - 1) // BLOCK) * BLOCK))
                    if sequential:
                        desired = MAX
                    count = min(desired, length - base)
                    _, fetched = self.client.request('read', path, base, count, version)
                    if len(fetched) != count:
                        raise OSError(errno.ESTALE, 'File length changed')
                    for i in range(0, len(fetched), BLOCK):
                        self.cache.put((path, version, base + i), fetched[i:i + BLOCK])
                    # Works even when the configured cache is smaller than one block.
                    chunk = fetched[:BLOCK]
                relative = offset - base
                n = min(len(chunk) - relative, end - offset)
                if n <= 0:
                    raise OSError(errno.EIO, 'Invalid cached block')
                data.extend(chunk[relative:relative + n])
                offset += n
                sequential = True
        except OSError:
            self.cache.invalidate(path)
            raise
        h['end'] = offset
        return bytes(data)

    def updated(self, path, previous, metadata, destination=None):
        self.cache.invalidate(path)
        if destination is not None:
            self.cache.invalidate(destination)
        for h in self.handles.values():
            if h['path'] == path and h['metadata']['version'] == previous:
                h['path'] = destination if destination is not None else path
                h['metadata'] = metadata
                h['checked'] = self.clock()
                h['end'] = None

    def mutate(self, op, path, expected, *args, payload=b''):
        self.check_write(path)
        # On an error the write may have reached disk. Drop cache and force existing
        # handles to revalidate rather than trusting a potentially stale version.
        self.cache.invalidate(path)
        try:
            return self.client.request(op, path, expected, *args, payload=payload)[0]
        except OSError:
            for h in self.handles.values():
                if h['path'] == path:
                    h['checked'] = float('-inf')
            raise

    def write(self, path, data, offset, fh):
        h = self.handle(fh)
        path = h['path']
        self.check_write(path)
        if (h['flags'] & os.O_ACCMODE) == os.O_RDONLY:
            raise OSError(errno.EBADF, 'Read-only handle')
        expected = h['metadata']['version']
        # Return a short write for a request larger than the transport cap.
        result = self.mutate('write', path, expected, offset, bool(h['flags'] & os.O_APPEND),
                             payload=bytes(data[:MAX]))
        self.updated(path, expected, result['metadata'])
        return result['count']

    def truncate(self, path, length, fh=None):
        self.check_write(path)
        h = self.handle(fh) if fh not in (None, 0) else None
        if h is not None and (h['flags'] & os.O_ACCMODE) == os.O_RDONLY:
            raise OSError(errno.EBADF, 'Read-only handle')
        if h is not None:
            path = h['path']
        expected = (h['metadata'] if h else self.stat(path))['version']
        result = self.mutate('truncate', path, expected, length)
        self.updated(path, expected, result['metadata'])
        return 0

    def mkdir(self, path, mode):
        self.check_write(path)
        self.client.request('mkdir', path, mode & 0o7777)
        return 0

    def unlink(self, path):
        self.check_write(path)
        if any(h['path'] == path for h in self.handles.values()):
            raise OSError(errno.EBUSY, 'Release open handles before unlink')
        self.mutate('unlink', path, self.stat(path)['version'])
        return 0

    def rmdir(self, path):
        self.check_write(path)
        self.mutate('rmdir', path, self.stat(path)['version'])
        return 0

    def rename(self, old, new, flags=0):
        self.check_write(old)
        if flags not in (0, 1):
            raise OSError(errno.EINVAL, 'Unsupported rename flags')
        expected = self.stat(old)['version']
        result = self.mutate('rename', old, expected, new)
        self.updated(old, expected, result, destination=new)
        return 0

    def access(self, path, mode):
        if mode & os.W_OK:
            self.check_write(path)
        self.stat(path)
        return 0

    def release(self, path, fh):
        self.handles.pop(fh, None)
        return 0

    def flush(self, path, fh):
        # Each successful write is already fsynced locally.
        return 0

    def fsync(self, path, datasync, fh):
        return self.flush(path, fh)


def mount(sock, path, writable):
    from mfusepy import FUSE, Operations, FuseOSError

    # Convert host errno to FUSE errno without leaking exception messages.
    class Adapter(Operations):
        pass

    def method(name):
        def call(self, *args, **kwargs):
            try:
                return getattr(project, name)(*args, **kwargs)
            except OSError as exc:
                raise FuseOSError(exc.errno or errno.EIO) from None
        return call

    project = Project(Client(sock), writable=writable)
    for name in ('getattr', 'readdir', 'open', 'read', 'write', 'create', 'truncate', 'access',
                 'mkdir', 'unlink', 'rmdir', 'rename', 'release', 'flush', 'fsync'):
        setattr(Adapter, name, method(name))
    def unsupported(self, *args):
        raise FuseOSError(errno.ENOTSUP if writable else errno.EROFS)
    for name in ('chmod', 'chown', 'utimens', 'symlink', 'link', 'mknod'):
        setattr(Adapter, name, unsupported)
    options = dict(foreground=True, nothreads=True, direct_io=True,
                   attr_timeout=0, entry_timeout=0, negative_timeout=0)
    if not writable:
        options['ro'] = True
    FUSE(Adapter(), path, **options)


if __name__ == '__main__':
    sock = socket.socket(fileno=int(sys.argv[1]))
    sock.settimeout(30)
    mount(sock, sys.argv[2], sys.argv[3] == '1')
