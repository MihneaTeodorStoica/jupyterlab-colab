"""Exercise the browser and managed WebSocket protocols with a real Linux PTY."""

import asyncio
from contextlib import asynccontextmanager
import json
import os
import secrets
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from tornado.httpclient import HTTPRequest
from tornado.testing import AsyncHTTPTestCase, gen_test
from tornado.websocket import websocket_connect

from jupyterlab_colab.errors import UserError
from jupyterlab_colab.server import _stop_jupyter_server_extension
from jupyterlab_colab.terminal import Shell
from tests import test_access
from tests.loopback import LoopbackProvider
from tests.tty_fixture import tty


async def stdin(ws, data):
    await ws.write_message({'type': 'stdin', 'content': [data]})


async def until(ws, marker):
    output = ''
    while marker not in output:
        raw = await ws.read_message()
        if raw is None:
            raise AssertionError(f'Unexpected terminal close after {output!r}')
        frame = json.loads(raw)
        if frame['type'] != 'stdout':
            raise AssertionError(frame)
        output += frame['content'][0]
    return output


class TerminalTest(AsyncHTTPTestCase):
    # Use the same authenticated, non-root Jupyter Server as the access tests.
    base = test_access.AccessTest.base
    api = test_access.AccessTest.api
    get_app = test_access.AccessTest.get_app

    def setUp(self):
        super().setUp()
        self.browser = str(uuid.uuid4())
        self.managed = self.root.parent / 'managed'
        self.relative = "colab-project-test/one user's files"
        self.cwd = self.managed / 'assignment' / 'content' / self.relative
        self.cwd.mkdir(parents=True)
        self.provider = LoopbackProvider(self.manager.private, managed=self.managed, servers={})
        self.session = SimpleNamespace(token=secrets.token_urlsafe(32), url='http://127.0.0.1', accelerator='T4')
        self.enterContext(patch.object(self.provider, '_session', return_value=self.session))

    def tearDown(self):
        for timer in self.manager.detached.values():
            timer.cancel()
        self.io_loop.run_sync(lambda: _stop_jupyter_server_extension(self.server))
        super().tearDown()

    async def connect(self, browser):
        url = self.get_url(self.api + 'terminals/shell/ws?browser=' + browser)
        return await websocket_connect(HTTPRequest(url.replace('http:', 'ws:', 1), headers=self.headers))

    @asynccontextmanager
    async def terminal(self, flush=None):
        async def synced():
            return True

        response = await self.http_client.fetch(self.get_url(self.api + 'state'), headers=test_access.AccessTest.token)
        self.headers = test_access.AccessTest.cookies(response) | {'Origin': self.get_url('').rstrip('/')}
        with tty() as fixture:
            proxy = await self.provider.proxy('assignment', 'endpoint')
            shell = Shell(proxy, '/content/' + self.relative, flush or synced)
            await shell.start()
            self.manager.terminals['vm']['shell'] = {'shell': shell, 'browser': self.browser}
            try:
                ws = await self.connect(self.browser)
                try:
                    self.assertEqual(json.loads(await ws.read_message()), {'type': 'ready', 'content': []})
                    yield ws, fixture
                finally:
                    ws.close()
            finally:
                await shell.close()

    @gen_test
    async def test_real_cwd_size_ansi_paste_and_file(self):
        async with self.terminal() as (ws, _):
            await ws.write_message({'type': 'set_size', 'content': [37, 109, -1, -1]})
            await stdin(ws, 'pwd; stty size; printf hello > from-shell.txt; '
                            "printf '\\033[32m✓\\033[0m\\n'\r")
            output = await until(ws, '\033[32m✓\033[0m\r\n')
            self.assertIn(f'{self.cwd}\r\n37 109\r\n', output)
            self.assertEqual((self.cwd / 'from-shell.txt').read_bytes(), b'hello')

    @gen_test
    async def test_interrupt_bypasses_pending_sync_without_replaying_input(self):
        syncing, proceed = asyncio.Event(), asyncio.Event()
        calls = 0

        async def flush():
            nonlocal calls
            calls += 1
            if calls == 2:
                syncing.set()
                await proceed.wait()

        async with self.terminal(flush) as (ws, _):
            await stdin(ws, "printf '\\nrunning\\n'; sleep 30\r")
            await until(ws, '\r\nrunning\r\n')
            await stdin(ws, "printf x >> ran; printf '\\nsubmitted\\n'\r")
            await syncing.wait()
            await stdin(ws, '\x03')
            await until(ws, 'loopback$ ')
            self.assertFalse((self.cwd / 'ran').exists())
            proceed.set()
            await until(ws, '\r\nsubmitted\r\n')
            self.assertEqual((self.cwd / 'ran').read_bytes(), b'x')
            self.assertEqual(calls, 2)

    @gen_test
    async def test_reattach_preserves_directory_and_output_while_away(self):
        gate = self.cwd / 'gate'
        os.mkfifo(gate)
        with open(gate, 'r+b', buffering=0) as pipe:
            async with self.terminal() as (ws, fixture):
                await stdin(ws, "mkdir child; cd child; printf '\\nwaiting\\n'; read -r msg < ../gate; "
                                "printf '\\nBEGIN\\n%524288s\\nreceived:%s\\n' '' \"$msg\"\r")
                await until(ws, '\r\nwaiting\r\n')
                ws.close()
                while await ws.read_message() is not None:
                    pass
                pipe.write(b'while-away\n')
                shell = self.manager.terminals['vm']['shell']['shell']
                while not shell.stdout.full():
                    await asyncio.sleep(.005)
                again = await self.connect(self.browser)
                try:
                    self.assertEqual(json.loads(await again.read_message())['type'], 'ready')
                    output = await until(again, '\r\nreceived:while-away\r\n')
                    payload = output.partition('BEGIN\r\n')[2].partition('\r\nreceived:')[0]
                    self.assertEqual(len(payload), 524288)
                    self.assertTrue(payload.isspace())
                    await stdin(again, 'pwd\r')
                    await until(again, f'{self.cwd}/child\r\n')
                    self.assertEqual(len(fixture.shells), 1)
                    self.assertNotIn('shell', self.manager.detached)
                finally:
                    again.close()

    @gen_test
    async def test_refuse_wrong_browser_and_malformed_input(self):
        async with self.terminal() as (ws, _):
            other = await self.connect(str(uuid.uuid4()))
            try:
                self.assertEqual(json.loads(await other.read_message())['type'], 'disconnect')
                self.assertIsNone(await other.read_message())
            finally:
                other.close()
            await ws.write_message({'type': 'stdin', 'content': ['touch rejected\r', 'unexpected']})
            while (frame := json.loads(await ws.read_message()))['type'] == 'stdout':
                pass
            self.assertEqual(frame['type'], 'disconnect')
            self.assertFalse((self.cwd / 'rejected').exists())

    @gen_test
    async def test_sync_failure_never_submits_command(self):
        async def fail():
            raise UserError('Simulated sync failure')

        async with self.terminal(fail) as (ws, _):
            await stdin(ws, 'touch forbidden\r')
            while (frame := json.loads(await ws.read_message()))['type'] == 'stdout':
                pass
            self.assertEqual(frame['type'], 'disconnect')
            self.assertIn('not sent', frame['content'][0])
            self.assertFalse((self.cwd / 'forbidden').exists())

    @gen_test
    async def test_shell_exit_drains_the_last_output_before_disconnect(self):
        async with self.terminal() as (ws, _):
            await stdin(ws, "printf '\\nlast line\\n'; exit\r")
            await until(ws, '\r\nlast line\r\n')
            while (frame := json.loads(await ws.read_message()))['type'] == 'stdout':
                pass
            self.assertEqual(frame['type'], 'disconnect')
            self.assertIn('closed', frame['content'][0])
            self.assertIsNone(await ws.read_message())

    @gen_test
    async def test_policy_denial_never_starts_a_shell_or_exposes_provider_details(self):
        self.session.accelerator = 'G4'
        with tty() as fixture:
            proxy = await self.provider.proxy('assignment', 'endpoint')
            shell = Shell(proxy, '/content', None)
            with self.assertRaisesRegex(UserError, 'denied terminal access') as error:
                await shell.start()
            self.assertNotIn(self.session.token, str(error.exception))
            self.assertNotIn('Simulated', str(error.exception))
            self.assertFalse(fixture.shells)
            await shell.close()


class OriginTest(unittest.IsolatedAsyncioTestCase):
    async def test_requires_an_https_origin_without_credentials_or_path(self):
        for url in ('http://127.0.0.1', 'wss://host', 'https://user@host', 'https://host/path',
                    'https://host?key=value', 'https://host#fragment', 'https://host:99999'):
            with self.subTest(url=url), self.assertRaisesRegex(UserError, 'runtime address'):
                await Shell({'url': url, 'headers': {}, 'token': 'secret'}, '/content', None).start()
