"""Read-only, bounded operations against an explicitly granted local tree."""

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import stat

from .remote_fs import CHUNK, directory, excluded, stamp

MAX_NAMES = 4096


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
                    st_atime=info.st_atime, st_mtime=info.st_mtime, st_ctime=info.st_ctime)

    def request(self, op, args):
        if not isinstance(args, list) or op not in ('stat', 'list', 'read'):
            raise OSError(errno.EINVAL, 'Invalid operation')
        if len(args) != (3 if op == 'read' else 1):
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
                            offset, size = args[1:]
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
