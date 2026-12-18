"""Runs in a dedicated managed helper kernel; forwards FUSE requests via comms."""

import asyncio
import errno
import json
import importlib.util
import os
from pathlib import Path
import socket
import subprocess
import sys


class Relay:
    def __init__(self, root, source, target, install=False, writable=False):
        self.root = Path(root)
        self.source = source
        self.target = target
        self.install = install
        self.writable = writable
        self.comm = self.task = self.proc = self.pending = self.writer = None
        self.number = 0

    def mounted(self):
        # Avoid any filesystem call into the mount itself: it might be waiting on us.
        return any(line.split()[4] == str(self.root) for line in
                   Path('/proc/self/mountinfo').read_text().splitlines())

    def listen(self):
        manager = sys.modules['IPython'].get_ipython().kernel.comm_manager
        manager.register_target(self.target, self.open)
        return True

    def open(self, comm, message):
        if self.comm is not None:
            comm.close()
            return
        self.comm = comm
        comm.on_msg(self.receive)
        comm.on_close(lambda _: self.stop())
        self.task = asyncio.create_task(self.run())

    def receive(self, message):
        content = message['content']['data']
        if content.get('close') is True:
            self.stop()
            return
        if self.pending and not self.pending.done() and content.get('id') == self.number:
            self.pending.set_result((content, message.get('buffers', [])))

    async def run(self):
        child = parent = None
        pump = None
        try:
            if self.mounted() or self.root.is_symlink():
                raise RuntimeError('Mount path is already occupied')
            self.root.mkdir(mode=0o700, exist_ok=True)
            if any(self.root.iterdir()):
                raise RuntimeError('Mount path is not empty')
            if importlib.util.find_spec('mfusepy') is None and self.install:
                installer = await asyncio.create_subprocess_exec(
                    sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check', 'mfusepy>=3,<4',
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    if await asyncio.wait_for(installer.wait(), 75):
                        raise RuntimeError('mfusepy installation failed')
                finally:
                    if installer.returncode is None:
                        installer.kill()
                        await installer.wait()
            parent, child = socket.socketpair()
            self.proc = subprocess.Popen(
                [sys.executable, '-c', self.source, str(child.fileno()), str(self.root), '1' if self.writable else '0'],
                pass_fds=(child.fileno(),), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            child.close()
            reader, self.writer = await asyncio.open_connection(sock=parent, limit=65536)
            parent = None
            pump = asyncio.create_task(self.forward(reader))
            for _ in range(150):
                if self.proc.poll() is not None or pump.done():
                    raise RuntimeError('FUSE helper exited')
                if self.mounted():
                    self.comm.send(data={'ready': True})
                    break
                await asyncio.sleep(.1)
            else:
                raise RuntimeError('FUSE mount did not become ready')
            await pump
            raise RuntimeError('FUSE transport closed')
        except asyncio.CancelledError:
            raise
        except Exception:
            self.comm.send(data={'failed': True})
        finally:
            if pump:
                pump.cancel()
                await asyncio.gather(pump, return_exceptions=True)
            if self.writer:
                self.writer.close()
            if parent:
                parent.close()
            if child:
                child.close()
            if self.proc:
                if self.proc.poll() is None:
                    self.proc.terminate()
                try:
                    await asyncio.to_thread(self.proc.wait, 3)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    await asyncio.to_thread(self.proc.wait)
            self.comm.send(data={'closed': True})

    async def forward(self, reader):
        while line := await reader.readline():
            request = json.loads(line)
            self.number += 1
            self.pending = asyncio.get_running_loop().create_future()
            if not isinstance(request, dict) or set(request) != {'op', 'args', 'size'}:
                raise ValueError('Invalid FUSE request')
            size = request.pop('size')
            if type(size) is not int or not 0 <= size <= 1024 * 1024 or (size and request['op'] != 'write'):
                raise ValueError('Invalid request payload')
            data = await reader.readexactly(size)
            self.comm.send(data={'id': self.number, **request}, buffers=[data] if data else [])
            timed_out = False
            try:
                reply, buffers = await asyncio.wait_for(self.pending, 25)
            except TimeoutError:
                reply, buffers = {'error': errno.EIO}, []
                timed_out = True
            payload = bytes(buffers[0]) if len(buffers) == 1 else b''
            if len(buffers) > 1 or len(payload) > 1024 * 1024:
                raise ValueError('Invalid reply payload')
            self.writer.write(json.dumps(dict(value=reply.get('value'), error=reply.get('error'),
                                               size=len(payload))).encode() + b'\n' + payload)
            await self.writer.drain()
            if timed_out:
                # Local mutation may have succeeded. Retire this channel; never replay.
                raise TimeoutError('Streaming request outcome unknown')

    def stop(self):
        if self.task and not self.task.done():
            self.task.cancel()
