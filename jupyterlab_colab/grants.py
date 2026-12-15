"""Local workspace grants and private, project-scoped Colab state."""

import os
import stat
from contextlib import contextmanager
from pathlib import Path

from .errors import UserError

PRIVATE_DIR = '.jupyterlab-colab'
_DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_PATH


@contextmanager
def _directory(path: Path, *, create=False):
    """Open every component relative to its pinned, non-symlink parent."""
    if not path.is_absolute():
        raise ValueError('Expected an absolute path')
    fd = os.open('/', _DIRECTORY)
    try:
        for part in path.parts[1:]:
            if part == '..':
                raise ValueError('Unexpected parent component')
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def account_directory() -> Path:
    config = Path(os.environ.get('XDG_CONFIG_HOME', ''))
    home = Path.home()
    if not config.is_absolute():
        config = home / '.config'
    # Some Linux distributions mount /home through a symlink.
    if config.is_relative_to(home):
        config = home.resolve() / config.relative_to(home)
    return config / 'jupyterlab-colab'


@contextmanager
def account_storage(path: Path, *, create=False):
    with _directory(path, create=create) as directory:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError('Unsafe account directory')
        yield directory


def _ignore_state(directory: int):
    # Ignore all extension data, including this file, without editing the user's repository.
    try:
        fd = os.open('.gitignore', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    except FileExistsError:
        fd = os.open('.gitignore', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, 'rb') as current:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or current.read(3) != b'*\n':
                raise ValueError('Invalid private ignore file')
    else:
        with os.fdopen(fd, 'wb') as out:
            out.write(b'*\n')


class Private:
    def __init__(self, root: Path):
        self.root = root

    def ensure(self) -> Path:
        """Create state only after consent. Never follow or repair an unsafe existing path."""
        try:
            with _directory(self.root) as root:
                try:
                    os.mkdir(PRIVATE_DIR, 0o700, dir_fd=root)
                except FileExistsError:
                    pass
                directory = os.open(PRIVATE_DIR, _DIRECTORY, dir_fd=root)
                try:
                    info = os.fstat(directory)
                    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                        raise ValueError('Invalid private directory permissions')
                    _ignore_state(directory)
                finally:
                    os.close(directory)
        except (OSError, ValueError):
            raise UserError(
                f'Cannot protect private Colab state. Check that {PRIVATE_DIR} is a writable '
                'directory you own with permissions 0700, not a symlink.'
            ) from None
        return self.root / PRIVATE_DIR

    def folders(self, cwd: Path) -> list[str]:
        """List safe ancestors from the launch directory up to the trusted server root."""
        try:
            relative = cwd.relative_to(self.root)
            if self.root.name.startswith('.') or any(part.startswith('.') for part in relative.parts):
                raise ValueError('Hidden or private path')
            with _directory(cwd):
                home = Path.home().resolve()
                folders = []
                folder = cwd
                while folder != folder.parent and folder != home:
                    folders.append(str(folder))
                    if folder == self.root:
                        break
                    folder = folder.parent
                if folders:
                    return folders
        except (OSError, ValueError):
            pass
        raise UserError(
            'Choose a visible local folder under the Jupyter server root. Home directories, '
            'the filesystem root, symlinks and private paths cannot be shared.'
        )

    def validate(self, cwd: Path, folder: str) -> Path:
        # Re-open the launch path: a parent may have changed while the dialog was open.
        if folder not in self.folders(cwd):
            raise UserError('Choose the launch folder or one of its listed parents.')
        return Path(folder)
