"""Exercise manager finalization without allocating a Colab assignment."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from jupyterlab_colab.errors import UserError
from jupyterlab_colab.ipc import Link
from jupyterlab_colab.runtime import Runtime, RuntimeManager


class Kernels(dict):
    async def shutdown_kernel(self, kernel):
        manager, link = self.pop(kernel)
        await manager.message(kernel, link, 'shutdown', dict(ok=self.ok, restart=False))

    ok = True


class LifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.km = Kernels()
        self.manager = m = RuntimeManager(SimpleNamespace(root_dir=root, kernel_manager=self.km))
        m.notify = Mock()
        m.provider = Mock(stop=AsyncMock())
        m.open()
        self.addAsyncCleanup(m.close)
        self.vm = vm = Runtime('abc', str(root), 'CPU', False, endpoint='owned')
        m.runtimes[vm.id] = vm
        self.link = self.attach('notebook')

    def attach(self, kernel):
        m = self.manager
        self.vm.kernels[kernel] = dict(kernel_id=kernel, document=kernel, cwd='.')
        link = m.control.links[kernel] = Link(writer=Mock(is_closing=Mock(return_value=False)))
        self.km[kernel] = m, link
        self.clean = True

        def respond(data):
            self.assertEqual(json.loads(data), {'control': 'drain'})
            link.clean = self.clean
            link.drained.set()

        link.writer.write.side_effect = respond
        return link

    async def test_server_stop_waits_for_drain_and_verifies_shutdown_once(self):
        m, link = self.manager, self.link
        link.busy = True
        requested = asyncio.Event()
        link.writer.write.side_effect = lambda _: requested.set()
        close = asyncio.create_task(m.close())
        await asyncio.wait_for(requested.wait(), 2)
        self.assertIn('notebook', self.km)
        m.provider.stop.assert_not_awaited()
        await m.message('notebook', link, 'idle', {})
        await m.message('notebook', link, 'drained', {'ok': True})
        await close
        self.assertTrue(link.shutdown_ok)
        await m.close()
        m.provider.stop.assert_awaited_once_with(self.vm.name, 'owned')
        self.assertEqual(json.loads(m.state_file.read_text())['runtimes'], [])

    async def test_last_notebook_hands_off_to_terminal_before_final_release(self):
        m, vm = self.manager, self.vm
        m.terminals[vm.id]['tty'] = dict(shell=AsyncMock(), browser='lab', cwd=vm.folder)
        sync = m.syncs[vm.id] = AsyncMock()
        sync.flush.return_value = True
        await m.close_kernel('notebook')
        self.assertFalse(vm.kernels)
        self.assertTrue(self.link.shutdown_ok)
        sync.flush.assert_awaited_once_with(terminal=True)
        sync.close.assert_not_awaited()
        m.provider.stop.assert_not_awaited()
        await asyncio.gather(m.close_terminal('tty', 'lab'), m.close_terminal('tty', 'lab'))
        sync.flush.assert_awaited_with(terminal=True, force=True)
        sync.close.assert_awaited_once()
        m.provider.stop.assert_awaited_once()
        self.assertFalse(m.runtimes)

    async def test_restart_and_other_kernel_do_not_release(self):
        m = self.manager
        second = self.attach('second')
        await m.message('second', second, 'shutdown', {'ok': True, 'restart': True})
        await m.close_kernel('notebook')
        self.assertEqual(list(self.vm.kernels), ['second'])
        m.provider.stop.assert_not_awaited()
        self.attach('second')
        await m.close_kernel('second')
        m.provider.stop.assert_awaited_once()

    async def test_failed_sync_keeps_kernel_and_requires_explicit_discard(self):
        m, vm = self.manager, self.vm
        self.clean = False
        with self.assertRaisesRegex(UserError, 'sync failed'):
            await m.close_kernel('notebook')
        self.assertIn('notebook', self.km)
        self.assertEqual(vm.status, 'Release blocked — sync failed')
        self.assertIn('Compute', vm.error)
        with self.assertRaises(UserError):
            await m.action('runtimes/abc/discard', {'confirm': False})
        m.provider.stop.assert_not_awaited()
        await m.action('runtimes/abc/discard', {'confirm': True})
        m.provider.stop.assert_awaited_once()

    async def test_failed_shutdown_and_stop_are_retryable(self):
        m, vm = self.manager, self.vm
        self.km.ok = False
        with self.assertRaisesRegex(UserError, 'confirm kernel shutdown'):
            await m.close_kernel('notebook')
        m.provider.stop.assert_not_awaited()
        m.provider.stop.side_effect = UserError('Stop failed')
        with self.assertRaisesRegex(UserError, 'Stop failed'):
            await m.action('runtimes/abc/release', {})
        self.assertEqual(vm.status, 'Release blocked')
        self.assertEqual(json.loads(m.state_file.read_text())['runtimes'][0]['endpoint'], 'owned')
        m.provider.stop.side_effect = None
        await m.action('runtimes/abc/release', {})
        self.assertFalse(m.runtimes)
