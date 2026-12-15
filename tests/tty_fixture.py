"""A disposable /colab/tty endpoint for tests. Only this fixture can use plain WS."""

import asyncio
import codecs
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import shlex
import subprocess
import termios
from unittest.mock import patch

from colab_cli.client import COLAB_CLIENT_AGENT_HEADER
from tornado import web
from tornado.httpserver import HTTPServer
from tornado.iostream import PipeIOStream, StreamClosedError
from tornado.netutil import bind_sockets
from tornado.websocket import WebSocketClosedError, WebSocketHandler, websocket_connect

from jupyterlab_colab import terminal
from tests.loopback import LoopbackProvider


class _Master(PipeIOStream):
    def read_from_fd(self, buf):
        try:
            return super().read_from_fd(buf)
        except OSError as exc:
            # On Linux the master reports EIO when the last slave closes.
            if exc.errno == errno.EIO:
                return 0
            raise


class _PTY(WebSocketHandler):
    process = None
    initial = True

    def initialize(self, fixture):
        self.fixture = fixture

    def prepare(self):
        agent = COLAB_CLIENT_AGENT_HEADER
        headers = self.request.headers
        token = headers.get('X-Colab-Runtime-Proxy-Token')
        if token not in self.fixture.assignments or headers.get(agent['key']) != agent['value']:
            raise web.HTTPError(401)
        self.content, denied = self.fixture.assignments[token]
        if denied:
            raise web.HTTPError(403, reason='Simulated terminal policy denial')

    def open(self):
        master, slave = os.openpty()
        self.stream = _Master(master)
        try:
            # Bash needs a controlling terminal for foreground jobs and Ctrl+C.
            self.process = subprocess.Popen(
                ['setsid', '--ctty', 'bash', '--noprofile', '--norc', '-i'],
                stdin=slave, stdout=slave, stderr=slave, cwd=self.content,
                env={'HOME': str(self.content.parent), 'PATH': os.defpath, 'LANG': 'C.UTF-8',
                     'TERM': 'xterm-256color', 'PS1': 'loopback$ ', 'HISTFILE': '/dev/null'},
            )
        except OSError:
            self.stream.close()
            raise
        finally:
            os.close(slave)
        self.fixture.shells.add(self)
        self.pump = asyncio.create_task(self._pump())

    async def _pump(self):
        decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        try:
            while True:
                chunk = await self.stream.read_bytes(16384, partial=True)
                data = decoder.decode(chunk)
                if data:
                    await self.write_message({'data': data})
        except (StreamClosedError, WebSocketClosedError):
            self.close(1000)

    async def on_message(self, message):
        frame = json.loads(message)
        if frame.keys() == {'rows', 'cols'}:
            termios.tcsetwinsize(self.stream.fileno(), (frame['rows'], frame['cols']))
            return
        data = frame['data']
        if self.initial:
            # Translate only the initial cd. The PTY receives all user input verbatim.
            command, option, path = shlex.split(data)
            assert (command, option) == ('cd', '--')
            directory = Path(path)
            if directory.is_relative_to('/content'):
                directory = self.content / directory.relative_to('/content')
            assert directory.resolve(strict=True).is_relative_to(self.content)
            data = 'cd -- ' + shlex.quote(str(directory)) + '\r'
            self.initial = False
        try:
            await self.stream.write(data.encode())
        except StreamClosedError:
            self.close(1000)

    def on_close(self):
        if self.process is None:
            return
        self.fixture.shells.discard(self)
        self.pump.cancel()
        self.stream.close()
        try:
            self.process.wait(timeout=.25)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process = None


class _Fixture:
    def __init__(self):
        self.assignments = {}
        self.shells = set()
        self.server = None

    def authorize(self, content, token, denied=False):
        # Lab creates its event loop after the context manager has been entered.
        if self.server is None:
            sockets = bind_sockets(0, address='127.0.0.1')
            self.origin = '127.0.0.1:' + str(sockets[0].getsockname()[1])
            self.server = HTTPServer(web.Application([(r'/colab/tty', _PTY, {'fixture': self})]))
            self.server.add_sockets(sockets)
        self.assignments[token] = (content.resolve(), denied)
        return 'https://' + self.origin

    def connect(self, request, **kwargs):
        assert request.url == 'wss://' + self.origin + '/colab/tty'
        request.url = 'ws://' + self.origin + '/colab/tty'
        return websocket_connect(request, **kwargs)

    def close(self):
        if self.server is not None:
            self.server.stop()
        for shell in tuple(self.shells):
            shell.close()
            shell.on_close()


@contextmanager
def tty():
    """Use with assignments(). G4 refuses a terminal, all other shapes run Bash."""
    fixture = _Fixture()
    proxy = LoopbackProvider.proxy

    async def terminal_proxy(provider, name, endpoint):
        connection = await proxy(provider, name, endpoint)
        session = provider._session(name, endpoint)
        connection['url'] = fixture.authorize(provider.managed / name / 'content', session.token,
                                              denied=session.accelerator == 'G4')
        return connection

    with (patch.object(LoopbackProvider, 'proxy', terminal_proxy),
          patch.object(terminal, 'websocket_connect', fixture.connect)):
        try:
            yield fixture
        finally:
            fixture.close()
