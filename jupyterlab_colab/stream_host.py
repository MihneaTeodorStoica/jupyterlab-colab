"""Bounded versioned operations against an explicitly granted local tree."""

from contextlib import contextmanager
import errno
import hashlib
import ctypes
import os
from pathlib import Path
import stat

from .remote_fs import CHUNK, directory, excluded, stamp

MAX_NAMES = 4096


def version(info):
    return hashlib.sha256(repr(stamp(info)).encode()).hexdigest()


def require_version(info, expected):
    if not isinstance(expected, str) or version(info) != expected:
        raise OSError(errno.ESTALE, 'File changed; reopen before retrying')


class ReadOnlyTree:
    def __init__(self, root):
        self.root = Path(root)
        if not self.root.is_absolute() or '..' in self.root.parts:
            raise OSError(errno.EINVAL, 'Invalid root')
        with self.anchor() as fd:
            self.identity = os.fstat(fd)

    def anchor(self):
        # Every component, including the project root, is opened without symlinks.
        return directory_at_root(self.root.parts[1:])

    def checked(self, fd):
        if not os.path.samestat(self.identity, os.fstat(fd)):
            raise OSError(errno.ESTALE, 'Project folder changed')

    @staticmethod
    def components(name):
        if not isinstance(name, str) or len(name) > 4096 or '\\' in name or '\0' in name:
            raise OSError(errno.EINVAL, 'Invalid path')
        if name == '/':
            return []
        if not name.startswith('/'):
            raise OSError(errno.EINVAL, 'Expected absolute mount path')
        parts = name[1:].split('/')
        if any(not p or p in ('.', '..') or excluded(p) for p in parts):
            raise OSError(errno.ENOENT, 'Excluded path')
        return parts

    @staticmethod
    def visible(info):
        return stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)

    @staticmethod
    def metadata(info):
        # Do not expose local account IDs; do preserve directory/file kind and execute bits.
        mode = stat.S_IFMT(info.st_mode) | (stat.S_IMODE(info.st_mode) & 0o555)
        return dict(st_mode=mode, st_size=info.st_size, st_nlink=info.st_nlink,
                    st_atime=info.st_atime, st_mtime=info.st_mtime, st_ctime=info.st_ctime,
                    version=version(info))

    def request(self, op, args, payload=b''):
        if op in ('write', 'truncate', 'create', 'mkdir', 'unlink', 'rmdir', 'rename'):
            raise OSError(errno.EROFS, 'Read-only streaming')
        if payload:
            raise OSError(errno.EINVAL, 'Unexpected payload')
        if not isinstance(args, list) or op not in ('stat', 'list', 'read'):
            raise OSError(errno.EINVAL, 'Invalid operation')
        if len(args) not in ((3, 4) if op == 'read' else (1,)):
            raise OSError(errno.EINVAL, 'Invalid arguments')
        parts = self.components(args[0])
        with self.anchor() as root:
            self.checked(root)
            if op == 'list':
                with directory(root, parts) as fd:
                    names = []
                    # Never enumerate hidden or credential names or unsafe entries.
                    with os.scandir(fd) as entries:
                        for entry in entries:
                            if excluded(entry.name):
                                continue
                            try:
                                info = entry.stat(follow_symlinks=False)
                            except FileNotFoundError:
                                continue
                            if self.visible(info):
                                names.append(entry.name)
                                if len(names) > MAX_NAMES:
                                    raise OSError(errno.EOVERFLOW, 'Directory too large')
                    with directory(root, parts) as current:
                        if not os.path.samestat(os.fstat(fd), os.fstat(current)):
                            raise OSError(errno.ESTALE, 'Directory replaced')
                    result = sorted(names), b''
            elif not parts:
                if op != 'stat':
                    raise OSError(errno.EISDIR, 'Directory')
                result = self.metadata(os.fstat(root)), b''
            else:
                with directory(root, parts[:-1]) as parent:
                    # O_PATH inspects special files without opening them for I/O.
                    fd = os.open(parts[-1], os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
                    try:
                        info = os.fstat(fd)
                        if not self.visible(info):
                            raise OSError(errno.ENOENT, 'Unsafe entry')
                        if op == 'stat':
                            result = self.metadata(info), b''
                        else:
                            offset, size = args[1:3]
                            if len(args) == 4:
                                require_version(info, args[3])
                            if type(offset) is not int or type(size) is not int or not 0 <= offset < 2**63 or not 0 <= size <= CHUNK:
                                raise OSError(errno.EINVAL, 'Invalid read range')
                            if not stat.S_ISREG(info.st_mode):
                                raise OSError(errno.EISDIR, 'Directory')
                            with open(f'/proc/self/fd/{fd}', 'rb', buffering=0) as source:
                                data = os.pread(source.fileno(), size, offset)
                                if stamp(os.fstat(source.fileno())) != stamp(info):
                                    raise OSError(errno.ESTALE, 'File changed during read')
                            result = None, data
                        with directory(root, parts[:-1]) as current:
                            actual = os.stat(parts[-1], dir_fd=current, follow_symlinks=False)
                            if stamp(actual) != stamp(info):
                                raise OSError(errno.ESTALE, 'Entry replaced')
                    finally:
                        os.close(fd)
            with self.anchor() as current:
                self.checked(current)
            return result


@contextmanager
def directory_at_root(parts):
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        with directory(fd, parts) as root:
            yield root
    finally:
        os.close(fd)


class WritableTree(ReadOnlyTree):
    """Write-through operations, with optimistic version checks and no replacement rename."""

    def __init__(self, root):
        super().__init__(root)
        self.protected = set()

    @staticmethod
    def metadata(info):
        value = ReadOnlyTree.metadata(info)
        value['st_mode'] = stat.S_IFMT(info.st_mode) | (stat.S_IMODE(info.st_mode) & 0o777)
        return value

    def protect(self, parts):
        name = '/'.join(parts)
        for path in self.protected:
            if name == path or path.startswith(name + '/') or name.startswith(path + '/'):
                raise OSError(errno.EBUSY, 'Unsaved local editor')

    @staticmethod
    def valid_size(value):
        if type(value) is not int or not 0 <= value < 2**63:
            raise OSError(errno.EINVAL, 'Invalid size or offset')

    def check_parent(self, root, parts, parent):
        with self.anchor() as current:
            self.checked(current)
        with directory(root, parts, create=False) as current:
            if not os.path.samestat(os.fstat(parent), os.fstat(current)):
                raise OSError(errno.ESTALE, 'Directory replaced')

    def request(self, op, args, payload=b''):
        if op in ('read', 'stat', 'list'):
            return super().request(op, args, payload)
        arity = {'create': 2, 'mkdir': 2, 'write': 4, 'truncate': 3,
                 'unlink': 2, 'rmdir': 2, 'rename': 3}
        if not isinstance(op, str) or op not in arity or not isinstance(args, list) or len(args) != arity[op]:
            raise OSError(errno.EINVAL, 'Invalid mutation')
        if not isinstance(payload, bytes) or len(payload) > CHUNK or (payload and op != 'write'):
            raise OSError(errno.EINVAL, 'Invalid mutation payload')
        parts = self.components(args[0])
        if not parts:
            raise OSError(errno.EPERM, 'Cannot mutate mount root')
        self.protect(parts)
        with self.anchor() as root:
            self.checked(root)
            with directory(root, parts[:-1]) as parent:
                leaf = parts[-1]
                self.check_parent(root, parts[:-1], parent)
                if op in ('create', 'mkdir'):
                    mode = args[1]
                    if type(mode) is not int or not 0 <= mode <= 0o7777:
                        raise OSError(errno.EINVAL, 'Invalid mode')
                    if op == 'mkdir':
                        os.mkdir(leaf, mode & 0o700, dir_fd=parent)
                    else:
                        fd = os.open(leaf, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                                     mode & 0o700, dir_fd=parent)
                        try:
                            os.fsync(fd)
                        finally:
                            os.close(fd)
                    os.fsync(parent)
                    self.check_parent(root, parts[:-1], parent)
                    return self.metadata(os.stat(leaf, dir_fd=parent, follow_symlinks=False)), b''

                fd = os.open(leaf, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
                try:
                    info = os.fstat(fd)
                    if not self.visible(info):
                        raise OSError(errno.ENOENT, 'Unsafe entry')
                    require_version(info, args[1])
                    if op == 'rmdir':
                        if not stat.S_ISDIR(info.st_mode):
                            raise OSError(errno.ENOTDIR, 'Expected directory')
                    elif not stat.S_ISREG(info.st_mode):
                        raise OSError(errno.EISDIR, 'Expected regular file')
                    self.check_parent(root, parts[:-1], parent)
                    require_version(os.stat(leaf, dir_fd=parent, follow_symlinks=False), args[1])
                    if op in ('unlink', 'rmdir'):
                        (os.unlink if op == 'unlink' else os.rmdir)(leaf, dir_fd=parent)
                        os.fsync(parent)
                        self.check_parent(root, parts[:-1], parent)
                        return None, b''
                    if op == 'rename':
                        dest = self.components(args[2])
                        if not dest:
                            raise OSError(errno.EPERM, 'Cannot replace mount root')
                        self.protect(dest)
                        with directory(root, dest[:-1]) as target:
                            self.check_parent(root, dest[:-1], target)
                            self.check_parent(root, parts[:-1], parent)
                            require_version(os.stat(leaf, dir_fd=parent, follow_symlinks=False), args[1])
                            rename_noreplace(parent, leaf, target, dest[-1])
                            os.fsync(parent)
                            os.fsync(target)
                            self.check_parent(root, dest[:-1], target)
                            return self.metadata(os.stat(dest[-1], dir_fd=target, follow_symlinks=False)), b''
                    if op == 'truncate':
                        self.valid_size(args[2])
                    else:
                        self.valid_size(args[2])
                        if type(args[3]) is not bool:
                            raise OSError(errno.EINVAL, 'Invalid append flag')
                    # O_PATH pinned the checked regular file; do not reopen by name.
                    out = os.open(f'/proc/self/fd/{fd}', os.O_WRONLY)
                    try:
                        require_version(os.fstat(out), args[1])
                        self.check_parent(root, parts[:-1], parent)
                        require_version(os.stat(leaf, dir_fd=parent, follow_symlinks=False), args[1])
                        if op == 'truncate':
                            os.ftruncate(out, args[2])
                            count = 0
                        else:
                            offset = os.fstat(out).st_size if args[3] else args[2]
                            count = os.pwrite(out, payload, offset)
                        os.fsync(out)
                        updated = os.fstat(out)
                        self.check_parent(root, parts[:-1], parent)
                        actual = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                        if not os.path.samestat(updated, actual) or actual.st_nlink != 1 or stamp(updated) != stamp(actual):
                            raise OSError(errno.ESTALE, 'Entry changed during mutation')
                        return dict(count=count, metadata=self.metadata(updated)), b''
                    finally:
                        os.close(out)
                finally:
                    os.close(fd)


def rename_noreplace(source_fd, source, target_fd, target):
    """Use Linux renameat2, never a check-then-overwrite fallback."""
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        syscall = libc.renameat2
    except AttributeError:
        raise OSError(errno.ENOSYS, 'Atomic no-replace rename unavailable') from None
    syscall.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    syscall.restype = ctypes.c_int
    if syscall(source_fd, os.fsencode(source), target_fd, os.fsencode(target), 1):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
