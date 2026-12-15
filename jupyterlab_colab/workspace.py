"""Reconcile a Linux workspace with one generation of a Colab mirror."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
import errno
import fcntl
import hashlib
from itertools import chain
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
from typing import BinaryIO, Protocol
import uuid

from .remote_fs import excluded


class WorkspaceError(RuntimeError):
    """The workspace could not be synchronized safely."""


class RemoteWorkspace(Protocol):
    """The adapter merges partial snapshots and checks destinations before commit."""

    def snapshot(self, dirty: set[str] | None = None) -> dict[str, str]: ...

    def upload(self, local: BinaryIO, relative: str, digest: str) -> None: ...

    def download(self, relative: str, local_temp: Path, previous: BinaryIO | None = None) -> None: ...

    def mkdir(self, relative: str) -> None: ...

    def delete(self, relative: str) -> None: ...


_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_SHA256 = re.compile(r"[0-9a-fA-F]{64}")


@dataclass(frozen=True, slots=True)
class _File:
    digest: str
    stamp: tuple[int, int, int, int, int]


def _stamp(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _descriptor_path(fd: int) -> Path:
    return Path(f"/proc/self/fd/{fd}")


def _absolute(path: Path) -> Path:
    path = path.absolute()
    if ".." in path.parts:
        raise WorkspaceError(f"Use a path without '..' for {str(path)!r}.")
    return Path("/", *path.parts[1:])


@contextmanager
def _directory(anchor: int, parts: Sequence[str], *, create: bool = False) -> Iterator[int]:
    directory = anchor
    try:
        for part in parts:
            try:
                child = os.open(part, _DIRECTORY, dir_fd=directory)
            except FileNotFoundError:
                if not create:
                    raise
                with suppress(FileExistsError):
                    os.mkdir(part, mode=0o700, dir_fd=directory)
                child = os.open(part, _DIRECTORY, dir_fd=directory)
            except NotADirectoryError as error:
                if stat.S_ISREG(os.stat(part, dir_fd=directory, follow_symlinks=False).st_mode):
                    raise
                raise WorkspaceError(f"Unsafe directory component {part!r}. Use a real directory, not a link or special file.") from error
            if directory != anchor:
                os.close(directory)
            directory = child
        yield directory
    finally:
        if directory != anchor:
            os.close(directory)


@contextmanager
def _absolute_directory(path: Path, *, create: bool = False) -> Iterator[int]:
    anchor = os.open("/", _DIRECTORY)
    try:
        with _directory(anchor, path.parts[1:], create=create) as directory:
            yield directory
    finally:
        os.close(anchor)


@contextmanager
def _regular_file(parent: int, name: str, relative: str) -> Iterator[tuple[int, os.stat_result]]:
    # O_PATH inspects a link or special file without opening it for I/O.
    fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise WorkspaceError(f"Unsafe local entry {relative!r}. Remove the link or special file from the workspace.")
        yield fd, info
    finally:
        os.close(fd)


def _digest(fd: int) -> str:
    with _descriptor_path(fd).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _entry(parent: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _changed(side: str, relative: str) -> WorkspaceError:
    return WorkspaceError(f"{side} file {relative!r} changed during workspace sync. Check both copies, then retry.")


def _expect(relative: str, actual: os.stat_result | None, expected: _File | None) -> None:
    if expected is None:
        if actual is None:
            return
    elif actual is not None:
        if expected.digest == "dir":
            # A change to a child also changes the directory modification time.
            if stat.S_ISDIR(actual.st_mode) and _stamp(actual)[:2] == expected.stamp[:2]:
                return
        elif stat.S_ISREG(actual.st_mode) and actual.st_nlink == 1 and _stamp(actual) == expected.stamp:
            return
    raise _changed("Local", relative)


def _parts(relative: str) -> list[str]:
    parts = relative.split("/")
    if "\\" in relative or "\0" in relative or any(part in ("", ".", "..") for part in parts):
        raise WorkspaceError("Unsafe workspace path. Use a canonical relative POSIX path.")
    try:
        relative.encode("utf-8")
    except UnicodeError:
        raise WorkspaceError("Unsafe workspace path. Use UTF-8 file names.") from None
    return parts


def _subset(files: dict[str, str], roots: set[str] | None) -> dict[str, str]:
    if roots is None:
        return files
    selected = {name: files[name] for name in roots if name in files}
    prefixes = tuple(name + "/" for name, value in selected.items() if value == "dir")
    if prefixes:
        selected.update((name, value) for name, value in files.items() if isinstance(name, str) and name.startswith(prefixes))
    return selected


def _digests(files: dict[str, _File]) -> dict[str, str]:
    return {name: entry.digest for name, entry in files.items()}


def _failure(error: Exception, where: str) -> WorkspaceError:
    if isinstance(error, ConnectionError):
        reason = "Colab connection lost. Reconnect"
    elif isinstance(error, OSError) and error.errno in (errno.ENOSPC, errno.EDQUOT):
        reason = "storage is full. Free disk space"
    elif isinstance(error, OSError) and error.errno == errno.EIO:
        reason = "state disk unavailable. Check storage"
    else:
        reason = "check the runtime, file permissions and available storage"
    return WorkspaceError(f"Cannot sync {where}: {reason}, then retry.")


@contextmanager
def _private(parent: int, name: str) -> Iterator[int]:
    with _directory(parent, (name,), create=True) as storage:
        info = os.fstat(storage)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise WorkspaceError("Workspace recovery and staging directories must be private. Check permissions.")
        yield storage


@contextmanager
def _staging_file(parent: int) -> Iterator[tuple[int, str]]:
    with tempfile.NamedTemporaryFile(dir=_descriptor_path(parent), prefix=".colab-sync-", delete=False) as staged:
        name = os.path.basename(staged.name)
        try:
            yield staged.fileno(), name
        finally:
            info = _entry(parent, name)
            if info is not None and os.path.samestat(info, os.fstat(staged.fileno())):
                with suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=parent)


def _publish(
    parent: int, staged: int, temporary: str, name: str, *, create: bool = False, source: int | None = None
) -> None:
    if source is None:
        source = parent
    info = _entry(source, temporary)
    if info is None or info.st_nlink != 1 or not os.path.samestat(info, os.fstat(staged)):
        raise WorkspaceError(f"Staging file for {name!r} was replaced. Stop other workspace writers, then retry.")
    if create:
        # A concurrent creation must not be overwritten after the last check.
        os.link(temporary, name, src_dir_fd=source, dst_dir_fd=parent, follow_symlinks=False)
        os.unlink(temporary, dir_fd=source)
    else:
        os.replace(temporary, name, src_dir_fd=source, dst_dir_fd=parent)


class Workspace:
    """One local writer and one assignment-specific, generation-specific state file.

    A successful sync makes both manifests equal. Only then can a dirty set
    replace a full scan. An interrupted sync checkpoints completed paths and
    forces a new scan, even if the next barrier reports no changes.
    """

    def __init__(self, root: Path, state_path: Path, remote: RemoteWorkspace):
        self.root = _absolute(root)
        self.state_path = _absolute(state_path)
        self.remote = remote
        self.progress: Callable[[int, int], None] | None = None
        self.protected: set[str] = set()
        self.conflicts: dict[str, dict[str, str | None]] = {}
        self._observed: dict[str, tuple[dict[str, str], dict[str, str]]] = {}
        self._local_files: dict[str, _File] = {}
        self._baseline: dict[str, str] = {}
        self._attached: RemoteWorkspace | None = None
        self._identity: tuple[int, int] | None = None
        self._state_stamp = None
        if self.root == self.state_path:
            raise WorkspaceError("The workspace state path must name a file, not the workspace root.")
        self._state_relative = (
            self.state_path.relative_to(self.root).as_posix() if self.state_path.is_relative_to(self.root) else None
        )

    def push(self) -> None:
        self.sync()

    def pull(self) -> None:
        self.sync()

    @contextmanager
    def _locked(self) -> Iterator[tuple[int, int]]:
        try:
            with _absolute_directory(self.root) as root:
                try:
                    fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise WorkspaceError("Another sync is using this workspace. Wait for it to finish, then retry.") from None
                info = os.fstat(root)
                identity = (info.st_dev, info.st_ino)
                if self._identity is not None and identity != self._identity:
                    raise WorkspaceError("Workspace root changed. Restore the original folder or mount, then retry.")
                self._identity = identity
                with _absolute_directory(self.state_path.parent, create=True) as state_dir:
                    yield root, state_dir
        except WorkspaceError:
            raise
        except (OSError, RuntimeError) as error:
            raise _failure(error, "workspace") from error

    def _roots(self, dirty: set[str]) -> set[str]:
        roots = set()
        for relative in dirty:
            if not isinstance(relative, str):
                raise WorkspaceError("Invalid workspace change notification.")
            parts = _parts(relative)
            if self._state_relative and (
                relative == self._state_relative or relative.startswith(self._state_relative + "/")
            ):
                continue
            if any(excluded(part) for part in parts):
                continue
            # A watcher may report a child before it reports a new parent.
            name = parts[0]
            for part in parts[1:]:
                if name in dirty or self._baseline.get(name) != "dir":
                    break
                name += "/" + part
            roots.add(name)
        return roots

    def sync(self, dirty: set[str] | None = None) -> None:
        """Reconcile both sides. None means a stale watcher or a full barrier."""
        warm = self._attached is self.remote
        if warm and dirty is not None and not dirty:
            return
        self._attached = None
        roots = self._roots(dirty) if warm and dirty is not None else None
        if roots is not None and not roots:
            self._attached = self.remote
            return
        with self._locked() as (root, state):
            current = _entry(state, self.state_path.name)
            if roots is None or (_stamp(current) if current else None) != self._state_stamp:
                roots = None
                self._baseline = self._read_state(state)
            try:
                local = self._local_snapshot(root, self._local_files, roots)
            except (FileNotFoundError, NotADirectoryError):
                if roots is None:
                    raise
                # A child notification can arrive after a rename of its parent.
                roots = None
                local = self._local_snapshot(root, self._local_files, roots)
            remote = self._remote_snapshot(roots)
            before = _subset(self._baseline, roots)
            wanted = self._merge(_digests(local), remote, before)
            result = self._apply(root, state, roots, local, remote, before, wanted)
            if roots is None:
                self._local_files = result
            else:
                for name in before.keys() - result.keys():
                    self._local_files.pop(name, None)
                self._local_files.update(result)
            current = _entry(state, self.state_path.name)
            self._state_stamp = _stamp(current) if current else None
            self._attached = self.remote

    def _manifest(self, data: object, *, state: bool = False, roots: set[str] | None = None) -> dict[str, str]:
        source = "workspace sync state" if state else "Colab workspace snapshot"
        if not isinstance(data, dict):
            raise WorkspaceError(f"Invalid {source}: expected a map of paths to file or directory records.")
        files = {}
        for relative, digest in _subset(data, roots).items():
            if not isinstance(relative, str):
                raise WorkspaceError(f"Invalid path in {source}.")
            parts = _parts(relative)
            if not state and any(part.endswith(".ipynb") for part in parts):
                raise WorkspaceError(f"Colab reported notebook path {relative!r}. Keep notebooks outside workspace sync.")
            if any(excluded(part) for part in parts):
                continue
            if self._state_relative and (
                relative == self._state_relative or relative.startswith(self._state_relative + "/")
            ):
                raise WorkspaceError(f"Workspace path {relative!r} collides with the local sync state file.")
            if not isinstance(digest, str) or (digest != "dir" and not _SHA256.fullmatch(digest)):
                raise WorkspaceError(f"Invalid SHA-256 digest for {relative!r} in {source}.")
            files[relative] = digest.lower()
        for name in files:
            parent = name.rpartition("/")[0]
            if parent and (roots is None or name not in roots) and files.get(parent) != "dir":
                raise WorkspaceError(f"Workspace file/directory collision or missing parent at {parent!r}.")
        return files

    def _read_state(self, parent: int) -> dict[str, str]:
        try:
            with _regular_file(parent, self.state_path.name, self.state_path.name) as (fd, _):
                with _descriptor_path(fd).open("r", encoding="utf-8") as source:
                    return self._manifest(json.load(source), state=True)
        except FileNotFoundError:
            return {}
        except (UnicodeError, ValueError):
            raise WorkspaceError("Cannot read workspace sync state. Restore the last valid state file before retrying.") from None

    def _write_state(self, parent: int) -> None:
        with _staging_file(parent) as (fd, name):
            with _descriptor_path(fd).open("w", encoding="utf-8") as target:
                json.dump(self._baseline, target, separators=(",", ":"))
                target.write("\n")
            os.fsync(fd)
            _publish(parent, fd, name, self.state_path.name)
            os.fsync(parent)

    def _local_snapshot(
        self, root: int, recent: dict[str, _File], roots: set[str] | None
    ) -> dict[str, _File]:
        files = {}
        device = os.fstat(root).st_dev

        def inspect(parent: int, name: str, relative: str, info: os.stat_result) -> None:
            if info.st_dev != device:
                raise WorkspaceError(f"Cannot sync a separate mount at {relative!r}. Use a single local filesystem.")
            stamp = _stamp(info)
            if stat.S_ISDIR(info.st_mode):
                files[relative] = _File("dir", stamp)
                with _directory(parent, (name,)) as directory:
                    _expect(relative, os.fstat(directory), files[relative])
                    walk(directory, relative + "/")
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                cached = recent.get(relative)
                if cached is not None and cached.stamp == stamp:
                    files[relative] = cached
                    return
                with _regular_file(parent, name, relative) as (fd, opened):
                    digest = _digest(fd)
                    files[relative] = _File(digest, _stamp(opened))
                    _expect(relative, _entry(parent, name), files[relative])
            else:
                raise WorkspaceError(f"Unsafe local entry {relative!r}. Remove the link or special file from the workspace.")

        def walk(directory: int, prefix: str) -> None:
            with os.scandir(directory) as entries:
                for entry in entries:
                    relative = prefix + entry.name
                    if excluded(entry.name) or relative == self._state_relative:
                        continue
                    _parts(relative)
                    inspect(directory, entry.name, relative, entry.stat(follow_symlinks=False))

        if roots is None:
            # Open a fresh stream for post-transfer verification on overlay filesystems.
            current = os.open(".", _DIRECTORY, dir_fd=root)
            try:
                walk(current, "")
            finally:
                os.close(current)
        else:
            for relative in roots:
                parts = relative.split("/")
                with _directory(root, parts[:-1]) as parent:
                    if (info := _entry(parent, parts[-1])) is not None:
                        inspect(parent, parts[-1], relative, info)
        return files

    def _remote_snapshot(self, roots: set[str] | None) -> dict[str, str]:
        return self._manifest(self.remote.snapshot(roots), roots=roots)

    def _merge(
        self, local: dict[str, str], remote: dict[str, str], before: dict[str, str]
    ) -> dict[str, str]:
        wanted = {}
        conflicts = set()
        for name in local.keys() | remote.keys() | before.keys():
            here, there, old = local.get(name), remote.get(name), before.get(name)
            if here == there or there == old:
                value = here
            elif here == old:
                value = there
            else:
                conflicts.add(name)
                continue
            if value is not None:
                wanted[name] = value

        # A removal of a directory conflicts with a new or edited descendant.
        for name in wanted.keys() | conflicts:
            parent = name.rpartition("/")[0]
            while parent:
                if parent in before or parent in local or parent in remote:
                    if wanted.get(parent) != "dir":
                        conflicts.add(parent)
                        conflicts.discard(name)
                        name = parent
                parent = parent.rpartition("/")[0]

        self.conflicts.clear()
        self._observed.clear()
        for name in sorted(conflicts):
            self.conflicts[name] = {"local": local.get(name), "remote": remote.get(name)}
            self._observed[name] = _subset(local, {name}), _subset(remote, {name})
        if conflicts:
            name = next(iter(self.conflicts))
            detail = ""
            if "dir" in (local.get(name), remote.get(name)):
                detail = "file/directory collision; "
                if local.get(name) == "dir":
                    detail += "a local directory occupies this path; "
            raise WorkspaceError(
                f"Workspace conflict: {detail}choose Keep local, Keep remote or Save both for {name!r}."
            )
        return wanted

    def _check_protected(self, name: str) -> None:
        if name in self.protected or any(path.startswith(name + "/") for path in self.protected):
            raise WorkspaceError(f"Save or close the unsaved editor for {name!r} before syncing.")

    def _apply(
        self, root: int, state: int, roots: set[str] | None, local: dict[str, _File],
        remote: dict[str, str], before: dict[str, str], wanted: dict[str, str],
    ) -> dict[str, _File]:
        removals = []
        writes = []
        completed = {}
        pending_bytes = 0
        for name in sorted(local.keys() | remote.keys() | before.keys()):
            here = local[name].digest if name in local else None
            there = remote.get(name)
            value = wanted.get(name)
            if here == there:
                if value != before.get(name):
                    completed[name] = value
                continue
            upload = here == value
            if not upload:
                self._check_protected(name)
            old = there if upload else here
            if old is not None and (value is None or "dir" in (old, value)):
                removals.append((name, upload, None, 0))
            if value is not None:
                size = local[name].stamp[2] if upload and value != "dir" else 0
                pending_bytes += size
                writes.append((name, upload, value, size))

        # Remove children before their parents. Lexical order creates parents first.
        removals.sort(key=lambda action: -action[0].count("/"))
        pending = len(removals) + len(writes)
        try:
            if pending and self.progress:
                self.progress(pending, pending_bytes)
            for name, upload, value, size in chain(removals, writes):
                try:
                    if upload:
                        self._apply_remote(root, name, local.get(name), value)
                    else:
                        self._apply_local(root, state, name, local, value)
                except WorkspaceError:
                    raise
                except (OSError, RuntimeError) as error:
                    raise _failure(error, repr(name)) from error
                completed[name] = value
                pending -= 1
                pending_bytes -= size
                if self.progress:
                    self.progress(pending, pending_bytes)

            if not removals and not writes:
                return local
            actual_remote = self._remote_snapshot(roots)
            if actual_remote != wanted:
                for name, upload, _, _ in chain(removals, writes):
                    if upload and actual_remote.get(name) != wanted.get(name):
                        completed.pop(name, None)
                changed = min(p for p in actual_remote.keys() | wanted.keys() if actual_remote.get(p) != wanted.get(p))
                raise _changed("Colab", changed)
            actual_local = self._local_snapshot(root, local, roots)
            digests = _digests(actual_local)
            if digests != wanted:
                changed = min(p for p in digests.keys() | wanted.keys() if digests.get(p) != wanted.get(p))
                raise _changed("Local", changed)
            return actual_local
        finally:
            # A later failure must not discard a previously verified common version.
            if completed:
                for name, digest in completed.items():
                    if digest is None:
                        self._baseline.pop(name, None)
                    else:
                        self._baseline[name] = digest
                self._write_state(state)

    @staticmethod
    def _expect_local(root: int, relative: str, expected: _File | None) -> None:
        parts = relative.split("/")
        try:
            with _directory(root, parts[:-1]) as parent:
                actual = _entry(parent, parts[-1])
        except (FileNotFoundError, NotADirectoryError):
            actual = None
        _expect(relative, actual, expected)

    @staticmethod
    @contextmanager
    def _reader(root: int, relative: str, expected: _File) -> Iterator[BinaryIO]:
        parts = relative.split("/")
        with _directory(root, parts[:-1]) as parent:
            with _regular_file(parent, parts[-1], relative) as (fd, info):
                _expect(relative, info, expected)
                with _descriptor_path(fd).open("rb") as source:
                    yield source

    def _apply_remote(self, root: int, relative: str, expected: _File | None, value: str | None) -> None:
        if value is None:
            self._expect_local(root, relative, expected)
            self.remote.delete(relative)
        elif value == "dir":
            self._expect_local(root, relative, expected)
            self.remote.mkdir(relative)
        else:
            with self._reader(root, relative, expected) as source:
                self.remote.upload(source, relative, value)
        self._expect_local(root, relative, expected)

    @contextmanager
    def _current_parent(self, root: int, parts: Sequence[str]) -> Iterator[int]:
        # A pinned directory can be moved outside the grant during a transfer.
        with _absolute_directory(self.root) as current:
            if not os.path.samestat(os.fstat(root), os.fstat(current)):
                raise WorkspaceError("Workspace root changed. Restore the original folder or mount, then retry.")
            with _directory(current, parts) as parent:
                yield parent

    def _apply_local(
        self, root: int, state: int, relative: str, local: dict[str, _File], value: str | None
    ) -> None:
        self._check_protected(relative)
        parts = relative.split("/")
        name = parts[-1]
        expected = local.get(relative)
        with self._current_parent(root, parts[:-1]) as parent:
            _expect(relative, _entry(parent, name), expected)
            if value is None:
                if expected.digest == "dir":
                    os.rmdir(name, dir_fd=parent)
                else:
                    os.unlink(name, dir_fd=parent)
                del local[relative]
            elif value == "dir":
                os.mkdir(name, mode=0o700, dir_fd=parent)
                with _directory(parent, (name,)) as directory:
                    local[relative] = _File("dir", _stamp(os.fstat(directory)))
            else:
                local[relative] = self._download(root, state, parent, relative, expected, value)

    def _download(
        self, root: int, state: int, parent: int, relative: str, expected: _File | None, digest: str
    ) -> _File:
        parts = relative.split("/")
        name = parts[-1]
        key = hashlib.sha256(f"{self.state_path.name}\0{relative}\0{digest}".encode()).hexdigest()
        # A failed transfer leaves only a private stage. The adapter verifies its
        # blocks before it reuses them. Never reopen a link as a writable file.
        with _private(state, ".staging") as storage:
            with suppress(FileExistsError):
                os.close(os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=storage))
            with _regular_file(storage, key, relative) as (pinned, _):
                with _descriptor_path(pinned).open("r+b") as staged:
                    fd = staged.fileno()
                    with self._reader(root, relative, expected) if expected else nullcontext() as previous:
                        self.remote.download(relative, _descriptor_path(fd), previous)
                    if _digest(fd) != digest:
                        raise WorkspaceError(f"Colab download of {relative!r} did not match its SHA-256 digest. Retry sync.")
                    with self._current_parent(root, parts[:-1]) as current:
                        if not os.path.samestat(os.fstat(parent), os.fstat(current)):
                            raise _changed("Local", relative)
                        info = _entry(current, name)
                        _expect(relative, info, expected)
                        if info is not None:
                            os.fchmod(fd, stat.S_IMODE(info.st_mode) & 0o777)
                        os.fsync(fd)
                        self._check_protected(relative)
                        _expect(relative, _entry(current, name), expected)
                        try:
                            _publish(current, fd, key, name, create=expected is None, source=storage)
                        except FileExistsError:
                            raise _changed("Local", relative) from None
                    return _File(digest, _stamp(os.fstat(fd)))

    def _copy_tree(
        self, source: int | None, destination: int, files: dict[str, str], old: str, new: str
    ) -> None:
        """Copy a conflict version to recovery, or from recovery to a new sibling."""
        for relative, digest in sorted(files.items()):
            target = new + relative[len(old):]
            parts = target.split("/")
            with _directory(destination, parts[:-1], create=True) as parent:
                if digest == "dir":
                    os.mkdir(parts[-1], mode=0o700, dir_fd=parent)
                    continue
                with _staging_file(parent) as (fd, temporary):
                    if source is None:
                        self.remote.download(relative, _descriptor_path(fd))
                    else:
                        src = relative.split("/")
                        with _directory(source, src[:-1]) as directory:
                            with _regular_file(directory, src[-1], relative) as (pinned, _):
                                with _descriptor_path(pinned).open("rb") as data, _descriptor_path(fd).open("wb") as out:
                                    shutil.copyfileobj(data, out, length=1024 * 1024)
                    if _digest(fd) != digest:
                        raise WorkspaceError(f"Recovery copy of {relative!r} failed its SHA-256 check. Retry sync.")
                    os.fsync(fd)
                    _publish(parent, fd, temporary, parts[-1], create=True)
                    os.fsync(parent)

    def resolve(self, path: str, choice: str) -> None:
        """Apply one observed conflict without changing other pending decisions."""
        if choice not in ("local", "remote", "both") or path not in self._observed:
            raise WorkspaceError("No matching workspace conflict. Refresh the workspace, then retry.")
        self._attached = None
        with self._locked() as (root, state):
            self._baseline = self._read_state(state)
            roots = {path}
            here, there = self._observed[path]
            local = self._local_snapshot(root, self._local_files, roots)
            remote = self._remote_snapshot(roots)
            if _digests(local) != here or remote != there:
                raise WorkspaceError(f"Workspace conflict for {path!r} changed. Refresh both versions, then retry.")
            keep_local = choice == "local" or (choice == "both" and bool(here))
            wanted = here if keep_local else there
            displaced = there if keep_local else here
            if not keep_local:
                self._check_protected(path)
            if displaced:
                side = "remote" if keep_local else "local"
                with _private(state, ".recovery") as recovery:
                    with _directory(recovery, (uuid.uuid4().hex, side), create=True) as archive:
                        self._copy_tree(None if keep_local else root, archive, displaced, path, path)
                        if choice == "both":
                            original = Path(path)
                            sibling = str(original.with_name(f"{original.stem}.remote-{uuid.uuid4().hex[:8]}{original.suffix}"))
                            self._check_protected(sibling)
                            if self._remote_snapshot({sibling}):
                                raise _changed("Colab", sibling)
                            self._copy_tree(archive, root, displaced, path, sibling)
                            roots.add(sibling)
                            wanted = here | {sibling + name[len(path):]: digest for name, digest in there.items()}
                            here = wanted
                # A writer can change either version during a large recovery copy.
                local = self._local_snapshot(root, local, roots)
                remote = self._remote_snapshot(roots)
                if _digests(local) != here or remote != there:
                    raise WorkspaceError(f"Workspace conflict for {path!r} changed during recovery. Refresh, then retry.")
            # A conflict in a new directory stops the initial scan before it can
            # checkpoint the common parents. Record them with the resolved path.
            parent = path.rpartition("/")[0]
            while parent:
                self._baseline[parent] = "dir"
                parent = parent.rpartition("/")[0]
            self._apply(root, state, roots, local, remote, _subset(self._baseline, roots), wanted)
            del self._observed[path]
            del self.conflicts[path]
