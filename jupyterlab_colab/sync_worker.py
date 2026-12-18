"""One isolated file-operation channel per VM. No notebook code runs here."""

import json
import logging
import os
from pathlib import Path
import select
import signal
import sys
import time
import uuid

from watchfiles._rust_notify import RustNotify, WatchfilesRustInternalError

from .ipc import LIMIT, frame
from .mirror import RemoteWorkspace
from .remote_fs import excluded
from .transport import ColabError, Transport
from .workspace import Workspace, WorkspaceError


class Sync:
    def __init__(self, config, emit):
        self.config = config
        self.emit = emit
        self.root = Path(config['folder'])
        self.remote = self.transport = self.workspace = None
        self.own = False
        self.denied = False
        self.cancelled = False
        self.dirty = set()
        self.changed = False
        self.stale = True
        self.last_progress = 0
        self.identity = self.root.stat()
        try:
            self.watch = RustNotify([str(self.root)], False, False, 300, True, False)
        except (OSError, WatchfilesRustInternalError):
            self.watch = None

    def tick(self):
        if self.cancelled:
            self.cancelled = False
            raise WorkspaceError('Transfer cancelled. Select Sync Now to retry.')

    def progress(self, files, size):
        self.tick()
        if time.monotonic() - self.last_progress >= .15:
            self.emit({'progress': f'{files} files · {size:,} bytes pending'})
            self.last_progress = time.monotonic()

    def notify(self):
        self.changed = True

    def changes(self):
        if self.watch is None:
            self.stale = True
            return
        try:
            events = self.watch.watch(5, 1, 2, None)
        except (OSError, WatchfilesRustInternalError, RuntimeError):
            self.watch.close()
            self.watch = None
            self.stale = self.changed = True
            return
        if not isinstance(events, set):
            return
        for _, name in events:
            path = Path(name)
            if path == self.root or not path.is_relative_to(self.root):
                self.stale = self.changed = True
                continue
            rel = path.relative_to(self.root)
            if not any(excluded(part) for part in rel.parts):
                self.dirty.add(rel.as_posix())
                self.changed = True

    def poll(self):
        self.changes()
        if self.remote:
            self.remote.poll()
        if self.changed:
            self.changed = False
            self.emit({'dirty': True})

    def detach(self):
        try:
            if self.remote:
                self.remote.close()
        finally:
            self.remote = None
            if self.transport:
                try:
                    if self.own:
                        self.transport.shutdown(False)
                finally:
                    self.transport.close()
                    self.transport = None
                    self.own = False

    def attach(self, idle, users, terminal):
        if self.own and terminal:
            return True
        if not terminal or not users:
            self.denied = False
        if terminal and not self.denied:
            try:
                helper = self.connect(None)
            except ColabError:
                self.denied = True
            else:
                if helper.client.id in users:
                    # A quota-limited service can return an existing user kernel.
                    helper.close()
                    self.denied = True
                else:
                    self.detach()
                    self.transport = helper
                    self.own = True
        if not self.own or not terminal:
            if not idle:
                return False
            if self.own or not self.transport or self.transport.client.id not in idle:
                self.detach()
                self.transport = self.connect(idle[0])
                if self.transport.client.id != idle[0]:
                    # The pinned HTTP client creates a kernel on a stale ID. Never adopt it.
                    self.own = self.transport.client.id not in users
                    self.detach()
                    raise ColabError('The selected file channel no longer exists. Restart the kernel.')
        if not self.remote:
            self.remote = RemoteWorkspace(self.transport, self.config['key'], None, self.tick, self.notify)
            generation = self.remote.generation
            path = Path(self.config['private']) / 'bridge' / f"{self.config['name']}-{generation}.json"
            if not self.workspace or self.workspace.state_path != path:
                self.workspace = Workspace(self.root, path, self.remote)
                self.workspace.progress = self.progress
            else:
                self.workspace.remote = self.remote
            self.stale = True
        return True

    def connect(self, kernel):
        return Transport(self.config['name'], endpoint=self.config['endpoint'], kernel_id=kernel,
                         session_id='jlcolab-' + uuid.uuid4().hex)

    def sync(self, *, idle, users, terminal=False, protected=(), force=False, resolution=None):
        self.cancelled = False
        if not os.path.samestat(self.identity, self.root.stat(follow_symlinks=False)):
            raise WorkspaceError('The local folder was replaced or unmounted. Restore it before syncing.')
        if not self.attach(idle, users, terminal):
            return {'status': 'Pending'}
        self.workspace.protected = set(protected)
        self.changes()
        remote = self.remote.barrier()
        paths = None if self.stale or force or remote is None else self.dirty | remote
        self.stale = True
        self.changed = False
        self.dirty.clear()
        if resolution:
            self.workspace.resolve(**resolution)
            paths = None
        self.workspace.sync(paths)
        self.stale = False
        return dict(status='Synced', generation=self.remote.generation,
                    helper=self.transport.client.id if self.own else '',
                    sent=self.remote.sent, received=self.remote.received)

    def close(self):
        if self.watch:
            self.watch.close()
        self.detach()


def main():
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    output = sys.stdout.buffer
    sys.stdout = sys.stderr

    def emit(message):
        output.write(frame(message))
        output.flush()

    # Do not let a buffered config read consume the first request before select().
    src = sys.stdin.buffer.raw
    config = json.loads(src.readline(LIMIT))
    if config.get('streaming'):
        from .streaming import Streaming
        worker = Streaming(config, emit)
    else:
        worker = Sync(config, emit)
    signal.signal(signal.SIGUSR1, lambda *_: setattr(worker, 'cancelled', True))
    try:
        while True:
            if not select.select([src], [], [], .005 if config.get('streaming') else .08)[0]:
                try:
                    worker.poll()
                except ColabError:
                    worker.stale = True
                    emit({'disconnected': True})
                    break
                continue
            line = src.readline(LIMIT)
            if not line:
                break
            command = json.loads(line)
            if config.get('streaming') and 'protect' in command:
                worker.protect(command['protect'])
                continue
            try:
                if command.get('close'):
                    worker.detach()
                    emit({'result': {}})
                    break
                result = worker.sync(**command)
            except (ColabError, WorkspaceError, OSError) as exc:
                worker.stale = True
                conflicts = worker.workspace.conflicts if worker.workspace else {}
                result = dict(status='Conflict' if conflicts else 'Disconnected' if isinstance(exc, ColabError) else 'Pending',
                              error=str(exc)[:1024] if not isinstance(exc, OSError) else 'File operation failed. Check space and permissions.',
                              versions={p: conflicts[p] for p in list(conflicts)[:8]})
            emit({'result': result})
    finally:
        worker.close()


if __name__ == '__main__':
    main()
