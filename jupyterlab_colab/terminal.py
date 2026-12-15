"""Bridge a JupyterLab terminal to one managed Colab TTY, without reconnecting the TTY."""

import asyncio
import json
import shlex
from urllib.parse import urlsplit

from tornado.httpclient import HTTPClientError, HTTPRequest
from tornado.websocket import WebSocketClosedError, WebSocketError, websocket_connect

from .errors import UserError
from .server import ColabSocket

_MIB = 1024 * 1024
_DENIED = 'Colab denied terminal access. Check your account, plan and runtime permissions.'
_LOST = 'The Colab terminal disconnected. Check the runtime before opening another terminal.'
_ENDED = 'The Colab terminal has closed.'


def _request(proxy):
    try:
        origin = urlsplit(proxy['url'])
        if (origin.scheme != 'https' or not origin.hostname or origin.username is not None
                or origin.path not in ('', '/') or origin.query or origin.fragment
                or '\\' in origin.netloc or origin.port == 0):
            raise ValueError
        headers = {**proxy['headers'], 'X-Colab-Runtime-Proxy-Token': proxy['token']}
        return HTTPRequest('wss://' + origin.netloc + '/colab/tty', headers=headers,
                           follow_redirects=False, connect_timeout=15, request_timeout=15)
    except ValueError:
        raise UserError('Invalid Colab runtime address. Reconnect from Manage Runtimes.') from None


def _decode(message):
    if not isinstance(message, str) or len(message) > 7 * _MIB:
        raise ValueError
    frame = json.loads(message)
    if not isinstance(frame, dict) or frame.keys() != {'type', 'content'}:
        raise ValueError
    content = frame['content']
    if not isinstance(content, list):
        raise ValueError
    if frame['type'] == 'stdin' and len(content) == 1:
        data = content[0]
        if isinstance(data, str) and len(data) <= _MIB and (data.isascii() or len(data.encode()) <= _MIB):
            return {'data': data}
    if (frame['type'] == 'set_size' and len(content) == 4
            and all(type(n) is int for n in content)
            and 0 < content[0] <= 65535 and 0 < content[1] <= 65535):
        return {'rows': content[0], 'cols': content[1]}
    raise ValueError


class Shell:
    """The manager owns the shell. A dropped browser connection does not own it."""

    def __init__(self, proxy: dict, cwd: str, flush):
        self._proxy = proxy
        self._cwd = cwd
        self._flush = flush
        self._upstream = None
        self._tasks = []
        self._stdin = asyncio.Queue(maxsize=512)
        self._queued = 0
        self.stdout = asyncio.Queue(maxsize=16)
        self.peer = None
        self.reason = ''

    async def start(self):
        if self._proxy is None:
            raise UserError('Open a new Colab terminal instead of reconnecting this shell.')
        proxy, self._proxy = self._proxy, None
        if not self._cwd.startswith('/') or any(ord(c) < 32 or ord(c) == 127 for c in self._cwd):
            raise UserError('Choose an absolute workspace path without terminal control characters.')
        try:
            request = _request(proxy)
            opening = websocket_connect(request, max_message_size=_MIB)
            try:
                self._upstream = await asyncio.shield(opening)
            except asyncio.CancelledError:
                # A cancelled handshake can still create a TTY on the provider.
                opening.add_done_callback(_close_unclaimed)
                raise
            await self._upstream.write_message({'data': f'cd -- {shlex.quote(self._cwd)}\r'})
            self._tasks = [asyncio.create_task(self._read()), asyncio.create_task(self._write())]
        except HTTPClientError as exc:
            if exc.code in (401, 402, 403, 404, 412, 429, 451):
                raise UserError(_DENIED) from None
            raise UserError(_LOST) from None
        except (OSError, WebSocketError, ValueError):
            raise UserError(_LOST) from None
        finally:
            if self._upstream is not None and not self._tasks:
                self._upstream.close()

    async def _read(self):
        try:
            while (raw := await self._upstream.read_message()) is not None:
                frame = json.loads(raw)
                if not isinstance(frame, dict) or not isinstance(frame.get('data'), str):
                    raise ValueError
                # Backpressure reaches the provider when the browser is away or slow.
                await self.stdout.put(frame['data'])
            code = self._upstream.close_code
            if code in (1008, 4001, 4003, 4401, 4403):
                reason = _DENIED
            else:
                reason = _ENDED if code == 1000 else _LOST
        except (OSError, WebSocketError, ValueError, RecursionError):
            reason = _LOST
        await self._end(reason)

    async def receive(self, frame):
        if self.reason:
            return
        data = frame.get('data')
        # Do not let a pending file transfer hold up signals or a resize.
        if data is None or (len(data) == 1 and data not in '\r\n' and (ord(data) < 32 or ord(data) == 127)):
            await self._send(frame)
        elif self._stdin.full() or self._queued + len(data) > 4 * _MIB:
            await self._end('Terminal input exceeded the queue limit. Check the last command before retrying.')
        else:
            self._queued += len(data)
            self._stdin.put_nowait(data)

    async def _write(self):
        while not self.reason:
            data = await self._stdin.get()
            if '\r' in data or '\n' in data:
                try:
                    if await self._flush() is False:
                        raise UserError('File sync is still pending.')
                except (UserError, OSError):
                    await self._end('Sync failed. The command was not sent. Use Sync Now before reopening the terminal.')
                    return
            await self._send({'data': data})
            self._queued -= len(data)

    async def _send(self, frame):
        try:
            await self._upstream.write_message(frame)
        except (OSError, WebSocketError):
            await self._end(_LOST)

    async def _end(self, reason):
        if self.reason:
            return
        self.reason = reason
        self._upstream.close()
        for task in self._tasks:
            if task is not asyncio.current_task():
                task.cancel()
        await self.stdout.put(None)

    async def close(self):
        self._proxy = None
        self.reason = self.reason or _ENDED
        if self._upstream is not None:
            self._upstream.close()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks.clear()
        if self.peer is not None:
            await self.peer.disconnect(self.reason)


def _close_unclaimed(future):
    if not future.cancelled() and future.exception() is None:
        future.result().close()


class TerminalSocket(ColabSocket):
    shell = None
    _delivery = None

    async def open(self, id):
        super().open()
        try:
            browsers = self.get_query_arguments('browser')
            if len(browsers) != 1:
                raise UserError('Missing or ambiguous terminal owner.')
            self.browser = browsers[0]
            self.id = id
            self.shell = self.manager.terminal_for(id, self.browser)
        except UserError as exc:
            await self.disconnect(str(exc))
            return
        previous, self.shell.peer = self.shell.peer, self
        if previous is not None:
            previous._delivery.cancel()
            previous.close()
        self._delivery = asyncio.create_task(self._deliver())

    async def _deliver(self):
        try:
            if not self.shell.reason:
                await self.write_message({'type': 'ready', 'content': []})
            while self.shell.peer is self:
                if self.shell.reason and self.shell.stdout.empty():
                    break
                data = await self.shell.stdout.get()
                if data is None:
                    break
                await self.write_message({'type': 'stdout', 'content': [data]})
            await self.disconnect(self.shell.reason)
        except WebSocketClosedError:
            self.close()

    async def on_message(self, message):
        if self.shell is None or self.shell.peer is not self:
            return
        try:
            frame = _decode(message)
        except (ValueError, RecursionError):
            await self.disconnect('Invalid Colab terminal message.')
            return
        await self.shell.receive(frame)

    async def disconnect(self, reason):
        try:
            async with asyncio.timeout(1):
                await self.write_message({'type': 'disconnect', 'content': [reason]})
        except (TimeoutError, WebSocketClosedError):
            pass
        self.close()

    def on_close(self):
        if self._delivery is not None:
            self._delivery.cancel()
        if self.shell is not None and self.shell.peer is self:
            self.shell.peer = None
            self.manager.terminal_disconnected(self.id, self.browser)
