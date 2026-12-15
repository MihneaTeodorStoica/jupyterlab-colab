"""Bounded, authenticated control frames between the server and its children."""

import asyncio
import json
import os
import secrets
import select
import socket
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path

from .errors import UserError
from .transport import ColabError

LIMIT = 65536


def frame(message):
    data = json.dumps(message, separators=(',', ':'), allow_nan=False).encode() + b'\n'
    if len(data) > LIMIT:
        raise ValueError('Oversized Colab control message.')
    return data


@dataclass
class Link:
    nonce: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    writer: asyncio.StreamWriter | None = None
    ready: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())
    drained: asyncio.Event = field(default_factory=asyncio.Event)
    stopped: asyncio.Event = field(default_factory=asyncio.Event)
    busy: bool = False
    clean: bool = False
    shutdown_ok: bool = False
    restarting: bool = False

    def send(self, command):
        if self.writer is None or self.writer.is_closing():
            raise UserError('Colab bridge disconnected. Check the runtime before retrying.')
        self.writer.write(frame({'control': command}))


class Control:
    def __init__(self, manager):
        self.manager = manager
        self.links = {}
        self.server = None
        self.lock = asyncio.Lock()

    async def register(self, kernel):
        async with self.lock:
            if self.server is None:
                # procfs keeps the sockaddr short and pins the owner-only directory.
                self.path = Path(f'/proc/{os.getpid()}/fd/{self.manager.lock}/bridge-{secrets.token_hex(8)}')
                self.server = await asyncio.start_unix_server(self.handle, self.path, limit=LIMIT)
                self.path.chmod(0o600)
            old = self.links.get(kernel)
            if old and old.writer:
                old.writer.close()
            link = self.links[kernel] = Link()
            return {'COLAB_SOCKET': str(self.path), 'COLAB_NONCE': link.nonce, 'COLAB_KERNEL': kernel}

    async def handle(self, reader, writer):
        link = None
        try:
            cred = writer.get_extra_info('socket').getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if struct.unpack('3i', cred)[1] != os.geteuid():
                return
            hello = json.loads(await asyncio.wait_for(reader.readline(), 5))
            if not isinstance(hello, dict) or not isinstance(hello.get('kernel'), str):
                return
            kernel = hello['kernel']
            candidate = self.links.get(kernel)
            if not candidate or not candidate.nonce or not secrets.compare_digest(candidate.nonce, hello.get('nonce', '')):
                return
            link = candidate
            link.nonce = ''
            link.writer = writer
            while raw := await reader.readline():
                data = json.loads(raw)
                if not isinstance(data, dict) or type(data.get('id')) is not int:
                    return
                number = data.pop('id')
                try:
                    value = await self.manager.message(kernel, link, data.pop('op', None), data)
                    response = {'id': number, 'value': value}
                except UserError as exc:
                    response = {'id': number, 'error': str(exc)}
                    if not link.ready.done():
                        link.ready.set_result(str(exc))
                writer.write(frame(response))
                await writer.drain()
        except (OSError, ValueError, TypeError, TimeoutError):
            # Invalid frames and EOF both invalidate this one-use connection.
            return
        finally:
            writer.close()
            if link is not None:
                link.writer = None
                if not link.ready.done():
                    link.ready.set_result('Colab disconnected during kernel startup.')
                link.stopped.set()
                if self.links.get(kernel) is link:
                    self.manager.lost(kernel, link)

    async def close(self):
        if self.server is not None:
            self.server.close()
            for link in self.links.values():
                if link.writer:
                    link.writer.close()
            await self.server.wait_closed()
            self.path.unlink(missing_ok=True)
            self.server = None


class Peer:
    @classmethod
    def from_env(cls):
        return cls(os.environ.pop('COLAB_SOCKET'), os.environ.pop('COLAB_KERNEL'), os.environ.pop('COLAB_NONCE'))

    def __init__(self, path, kernel, nonce):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect(path)
        self.sock.sendall(frame({'kernel': kernel, 'nonce': nonce}))
        self.buffer = bytearray()
        self.controls = []
        self.replies = {}
        self.serial = 0
        self.tick = None

    def _read(self, timeout):
        if not select.select([self.sock], [], [], timeout)[0]:
            return
        chunk = self.sock.recv(LIMIT)
        if not chunk:
            raise ColabError('The local Colab manager disconnected.')
        self.buffer.extend(chunk)
        while (end := self.buffer.find(b'\n')) >= 0:
            if end >= LIMIT:
                raise ColabError('Invalid Colab control frame.')
            item = json.loads(self.buffer[:end])
            del self.buffer[:end + 1]
            if 'control' in item:
                self.controls.append(item['control'])
            else:
                self.replies[item['id']] = item
        if len(self.buffer) >= LIMIT:
            raise ColabError('Invalid Colab control frame.')

    def poll(self):
        self._read(0)
        commands, self.controls = self.controls, []
        return commands

    def request(self, op, **fields):
        self.serial += 1
        number = self.serial
        self.sock.sendall(frame(dict(id=number, op=op, **fields)))
        deadline = time.monotonic() + 600
        while number not in self.replies:
            self._read(.025 if self.tick else 1)
            if number not in self.replies and self.tick:
                self.tick()
            if time.monotonic() >= deadline:
                raise ColabError('Colab did not confirm the operation. Check Manage Runtimes.')
        result = self.replies.pop(number)
        if 'error' in result:
            raise ColabError(result['error'])
        return result['value']

    def close(self):
        self.sock.close()
