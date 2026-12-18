"""Serialize every VM's writes to the same local workspace."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import signal
import sys

from .errors import UserError
from .ipc import LIMIT, frame


def command(vm):
    return [sys.executable, '-I', '-m', 'jupyterlab_colab.sync_worker']


def key(folder):
    return hashlib.sha256(os.fsencode(folder)).hexdigest()[:32]


class Coordinator:
    def __init__(self, manager, vm):
        self.manager = manager
        self.vm = vm
        self.lock = manager.transfers[vm.folder]
        self.process = self.reader = self.reply = self.timer = None
        self.pending = False
        self.progress = self.helper = ''
        self.versions = {}
        self.closed = False
        self.sent = self.received = 0

    def schedule(self):
        if self.closed or self.timer or self.versions:
            return
        self.pending = True
        self.timer = asyncio.get_running_loop().call_later(.15, self.start_flush)

    def start_flush(self):
        self.timer = None
        if self.pending and not self.closed:
            asyncio.create_task(self.background())

    async def background(self):
        if self.vm.status.startswith('Release blocked') or self.vm.status == 'Releasing':
            return
        try:
            await self.flush()
        except UserError:
            # flush has already published the recovery action. Do not retry a write.
            self.pending = False

    async def launch(self):
        vm = self.vm
        self.process = await asyncio.create_subprocess_exec(
            *command(vm), cwd=self.manager.private, env=self.manager.provider.environment(), umask=0o077,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            limit=LIMIT,
        )
        self.process.stdin.write(frame(dict(folder=vm.folder, private=str(self.manager.private),
                                            key=key(vm.folder), endpoint=vm.endpoint, name=vm.name,
                                            streaming=getattr(vm, 'streaming', False),
                                            stream_install=getattr(vm, 'stream_install', False),
                                            stream_write=getattr(vm, 'stream_write', False))))
        self.reader = asyncio.create_task(self.listen(self.process))

    async def listen(self, child):
        try:
            while line := await child.stdout.readline():
                event = json.loads(line)
                if 'result' in event:
                    if self.reply and not self.reply.done():
                        self.reply.set_result(event['result'])
                elif 'dirty' in event:
                    self.schedule()
                elif 'progress' in event:
                    self.progress = event['progress']
                    self.manager.notify()
        except (ValueError, OSError):
            child.terminate()
        finally:
            if self.reply and not self.reply.done():
                self.reply.set_exception(UserError('File channel disconnected. Select Sync Now to reconnect.'))
            if not self.closed and self.process is child:
                self.vm.status = 'Disconnected'
                self.vm.error = 'File channel disconnected. Select Sync Now before releasing the runtime.'
                self.manager.save()

    async def request(self, data):
        if not self.process or self.reader.done():
            await self.launch()
        self.reply = asyncio.get_running_loop().create_future()
        try:
            self.process.stdin.write(frame(data))
            await self.process.stdin.drain()
            async with asyncio.timeout(600):
                return await asyncio.shield(self.reply)
        except TimeoutError:
            self.process.kill()
            await self.reader
            raise UserError('File operation timed out. Check both versions before retrying.') from None
        except (OSError, ValueError):
            raise UserError('Could not send file request. Check the workspace and reconnect.') from None
        except asyncio.CancelledError:
            self.cancel()
            await asyncio.gather(self.reply, return_exceptions=True)
            raise
        finally:
            self.reply = None

    def channels(self, current=None):
        users, idle = [], []
        for kernel, record in self.vm.kernels.items():
            if 'kernel_id' not in record:
                continue
            users.append(record['kernel_id'])
            link = self.manager.control.links.get(kernel)
            if link and link.writer and (kernel == current or not link.busy):
                idle.append(record['kernel_id'])
        return users, idle

    async def flush(self, current=None, *, force=False, resolution=None, terminal=None):
        async with self.lock:
            vm = self.vm
            if self.closed:
                raise UserError('This file channel is closed.')
            self.pending = False
            users, idle = self.channels(current)
            if terminal is None:
                terminal = bool(self.manager.terminals.get(vm.id))
            if not idle and not terminal:
                self.pending = True
                vm.status = 'Pending'
                self.manager.notify()
                return False
            vm.status = 'Syncing'
            self.manager.notify()
            protected = [p.relative_to(vm.folder).as_posix() for paths in self.manager.editors.values()
                         for p in paths if p.is_relative_to(vm.folder)]
            try:
                result = await self.request(dict(idle=idle, users=users, terminal=terminal, protected=protected,
                                                 force=force, resolution=resolution))
            except UserError as exc:
                result = dict(status='Disconnected', error=str(exc))
            self.progress = ''
            vm.error, vm.status = result.get('error', ''), result['status']
            self.versions = result.get('versions', {})
            if result.get('generation'):
                vm.generation = result['generation']
                self.helper = result['helper']
                self.sent, self.received = result['sent'], result['received']
            self.pending |= vm.status == 'Pending' and not vm.error
            if vm.error or vm.generation != getattr(self, 'saved', None):
                self.saved = vm.generation
                self.manager.save()
            else:
                self.manager.notify()
            if vm.error:
                raise UserError(vm.error)
            return vm.status in ('Synced', 'Streaming (read-only)', 'Streaming (write-through)')

    def cancel(self):
        if self.reply and self.process and self.process.returncode is None:
            self.process.send_signal(signal.SIGUSR1)

    async def protect(self):
        child = self.process
        if not getattr(self.vm, 'stream_write', False) or not child or self.reader.done():
            return
        paths = [p.relative_to(self.vm.folder).as_posix() for entries in self.manager.editors.values()
                 for p in entries if p.is_relative_to(self.vm.folder)]
        try:
            child.stdin.write(frame({'protect': paths}))
            await child.stdin.drain()
        except (OSError, ValueError):
            # Never keep serving writes if the protection update cannot be delivered.
            if child.returncode is None:
                child.kill()

    async def close(self):
        if self.timer:
            self.timer.cancel()
        async with self.lock:
            self.closed = True
            if self.process:
                try:
                    if not self.reader.done():
                        async with asyncio.timeout(20):
                            result = await self.request({'close': True})
                            if result.get('error'):
                                raise UserError(result['error'])
                except TimeoutError:
                    raise UserError('Could not confirm file helper shutdown.') from None
                finally:
                    self.process.stdin.close()
                    if self.process.returncode is None and not self.reader.done():
                        try:
                            await asyncio.wait_for(self.process.wait(), 3)
                        except TimeoutError:
                            self.process.kill()
                    await self.process.wait()
                    await self.reader
                    self.process = None
