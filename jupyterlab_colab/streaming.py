"""Experimental streaming worker: a dedicated helper serves versioned FUSE RPC."""

import ast
import errno
from importlib.resources import files
import json
import time
import uuid

from jupyter_client.session import Session

from . import transport as channels
from .stream_host import ReadOnlyTree, WritableTree
from .transport import ColabError, Transport, wait_for_reply
from .workspace import WorkspaceError


class Streaming:
    def __init__(self, config, emit):
        self.config = config
        self.emit = emit
        self.writable = config.get('stream_write') is True
        self.tree = (WritableTree if self.writable else ReadOnlyTree)(config['folder'])
        self.transport = self.workspace = None
        self.cancelled = self.stale = False
        self.ready = self.closed = self.failed = False
        self.generation = uuid.uuid4().hex
        self.ident = 'jlcolab-stream-' + self.generation
        self.session = Session(session=self.ident, metadata={'jupyterlab_colab': True})
        self.sent = self.received = self.last_request = 0

    def send(self, kind, data, payload=b'', **fields):
        message = self.session.msg(kind, content=dict(comm_id=self.ident, data=data, **fields))
        if payload:
            message['buffers'] = [payload]
        self.transport.send('shell', message)

    def message(self, channel, message):
        if channel != 'iopub' or message['content'].get('comm_id') != self.ident:
            return
        if message['msg_type'] == 'comm_close':
            self.closed = True
            return
        if message['msg_type'] != 'comm_msg':
            return
        data = message['content'].get('data')
        if not isinstance(data, dict):
            raise ColabError('Invalid streaming request.')
        if data.get('ready') is True:
            self.ready = True
        elif data.get('failed') is True:
            self.failed = True
        elif data.get('closed') is True:
            self.closed = True
        elif type(data.get('id')) is int and 0 < data['id'] < 2**63:
            number = data['id']
            if number <= self.last_request:
                raise ColabError('Duplicate streaming request; mutation was not replayed.')
            self.last_request = number
            try:
                buffers = message.get('buffers', [])
                if (not isinstance(buffers, (tuple, list)) or len(buffers) > 1 or
                        buffers and (data.get('op') != 'write' or not isinstance(buffers[0], (bytes, bytearray, memoryview)) or len(buffers[0]) > 1024 * 1024)):
                    raise OSError(errno.EINVAL, 'Invalid request payload')
                incoming = bytes(buffers[0]) if buffers else b''
                self.received += len(incoming)
                value, payload = self.tree.request(data.get('op'), data.get('args'), incoming)
                if len(json.dumps(value).encode()) > 480 * 1024:
                    raise OSError(errno.EOVERFLOW, 'Reply too large')
            except (OSError, ValueError, TypeError) as exc:
                self.send('comm_msg', dict(id=number, error=getattr(exc, 'errno', None) or errno.EIO))
            else:
                self.send('comm_msg', dict(id=number, value=value), payload)
                self.sent += len(payload)
        else:
            raise ColabError('Invalid streaming request.')

    def tick(self):
        if self.cancelled:
            self.cancelled = False
            raise WorkspaceError('Streaming setup cancelled.')

    def poll(self):
        if self.transport:
            if not self.transport.connected:
                raise ColabError('Streaming channel disconnected. Release this runtime before retrying.')
            for channel, message in self.transport.receive():
                self.message(channel, message)
            if self.failed or self.closed:
                raise ColabError('Streaming mount stopped or failed. Check fuse and mfusepy on Colab; release the runtime before retrying.')

    def start(self, users):
        self.transport = Transport(self.config['name'], endpoint=self.config['endpoint'],
                                   session_id=self.ident)
        if self.transport.client.id in users:
            self.transport.close()
            self.transport = None
            raise WorkspaceError('Streaming needs a separate managed helper kernel. No files have been uploaded.')
        self.ready = self.closed = self.failed = False
        self.last_request = 0
        source = files(__package__).joinpath('stream_remote.py').read_text(encoding='utf-8')
        daemon = files(__package__).joinpath('stream_daemon.py').read_text(encoding='utf-8')
        root = str(channels.REMOTE_ROOT / ('colab-project-' + self.config['key']))
        name = '_' + self.ident.replace('-', '_')
        lookup = f"__import__('sys').modules[{name!r}]"
        code = (f"exec(compile({source!r}, '<Colab streaming relay>', 'exec'), "
                f"__import__('sys').modules.setdefault({name!r}, "
                f"__import__('types').ModuleType({name!r})).__dict__)\n"
                f"{lookup}.relay = {lookup}.Relay({root!r}, {daemon!r}, {self.ident!r}, "
                f"{bool(self.config.get('stream_install'))!r}, {self.writable!r})")
        request = self.session.msg('execute_request', content=dict(
            code=code, silent=True, store_history=False, allow_stdin=False, stop_on_error=False,
            user_expressions={'mount': f'{lookup}.relay.listen()'}))
        try:
            reply = wait_for_reply(self.transport, request, self.message, self.tick)
            result = reply.get('user_expressions', {}).get('mount', {})
            if reply.get('status') != 'ok' or result.get('status') != 'ok' or ast.literal_eval(result['data']['text/plain']) is not True:
                raise WorkspaceError('Could not initialize the streaming helper.')
            self.send('comm_open', {}, target_name=self.ident)
            deadline = time.monotonic() + (110 if self.config.get('stream_install') else 25)
            while not self.ready and time.monotonic() < deadline:
                self.tick()
                self.poll()
                time.sleep(.005)
            if not self.ready:
                raise WorkspaceError('FUSE mount did not start. Check fuse3 and mfusepy on Colab.')
        except (ColabError, WorkspaceError, OSError, ValueError, KeyError, SyntaxError, TypeError):
            self.detach()
            raise

    def sync(self, *, idle, users, terminal=False, protected=(), force=False, resolution=None):
        if resolution:
            raise WorkspaceError('Conflict resolution is not supported in streaming mode; reopen changed files.')
        self.protect(protected)
        if not self.transport:
            self.start(users)
        self.poll()
        return dict(status='Streaming (write-through)' if self.writable else 'Streaming (read-only)',
                    generation=self.generation, helper=self.transport.client.id, sent=self.sent, received=self.received)

    def protect(self, paths):
        if self.writable:
            self.tree.protected = set(paths)

    def detach(self):
        if not self.transport:
            return
        transport, self.transport = self.transport, None
        # The helper is exclusively owned by this worker. Stopping it cannot stop a user kernel.
        try:
            if self.ready and not self.closed and transport.connected:
                self.transport = transport
                try:
                    self.send('comm_msg', {'close': True})
                    deadline = time.monotonic() + 5
                    while not self.closed and time.monotonic() < deadline:
                        for channel, message in transport.receive():
                            self.message(channel, message)
                        time.sleep(.01)
                finally:
                    self.transport = None
            transport.shutdown(False)
        finally:
            transport.close()

    def close(self):
        self.detach()
