"""Exercise the isolated coordinator with real kernel channels, without a Google VM."""

import asyncio
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from tests.loopback import assignments
from jupyterlab_colab.coordinator import key
from jupyterlab_colab.errors import UserError
from jupyterlab_colab.remote_fs import CHUNK
from jupyterlab_colab.runtime import RuntimeManager
from jupyterlab_colab.sync_worker import Sync
from jupyterlab_colab.transport import ColabError


class FallbackTest(unittest.TestCase):
    def test_denied_or_aliased_helper_waits_for_idle_and_never_deletes_user_kernel(self):
        for refused in (True, False):
            with self.subTest(refused=refused), tempfile.TemporaryDirectory() as folder:
                worker = Sync({'folder': folder, 'private': folder, 'key': 'test', 'name': 'demo'}, Mock())
                self.addCleanup(worker.close)
                alias = Mock()
                alias.client.id = 'notebook'
                user = Mock()
                user.client.id = 'notebook'
                worker.connect = Mock(side_effect=[ColabError('denied') if refused else alias, user])
                self.assertFalse(worker.attach([], ['notebook'], terminal=True))
                with patch('jupyterlab_colab.sync_worker.RemoteWorkspace') as adapter:
                    adapter.return_value.generation = 'a' * 32
                    self.assertTrue(worker.attach(['notebook'], ['notebook'], terminal=True))
                worker.detach()
                self.assertEqual(worker.connect.call_count, 2)
                alias.shutdown.assert_not_called()
                user.shutdown.assert_not_called()

    def test_overflow_invalidates_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            worker = Sync({'folder': folder}, Mock())
            self.addCleanup(worker.close)
            worker.stale = False
            worker.watch.close()
            worker.watch = Mock()
            worker.watch.watch.side_effect = RuntimeError('overflow')
            worker.changes()
            self.assertTrue(worker.stale)
            self.assertTrue(worker.changed)

class SyncTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.enterContext(assignments(base / 'managed'))
        root = base / 'project'
        self.folder = root / 'notebooks'
        self.folder.mkdir(parents=True)
        self.manager = m = RuntimeManager(SimpleNamespace(root_dir=root, kernel_manager={}))
        self.addAsyncCleanup(m.close)
        m.notify = Mock()
        await m.action('login', {})
        self.vm = vm = await m.allocate(str(self.folder), 'CPU', False)
        self.remote = base / 'managed' / vm.name / 'content' / ('colab-project-' + key(vm.folder))
        m.terminals[vm.id]['tty'] = dict(shell=AsyncMock(), browser='test', cwd=str(self.folder))
        self.sync = m.coordinator(vm)

    async def until(self, condition):
        async with asyncio.timeout(6):
            while not condition():
                await asyncio.sleep(.035)

    async def test_real_binary_deltas_warm_barriers_and_external_writes(self):
        (self.folder / 'empty').mkdir()
        (self.folder / 'data.csv').write_text('x,y\n1,2\n')
        (self.folder / 'notes.ipynb').write_text('private')
        checkpoint = self.folder / 'weights.bin'
        initial = os.urandom(3 * CHUNK + 25)
        checkpoint.write_bytes(initial)
        await self.sync.flush()
        self.assertTrue(self.sync.helper)
        self.assertTrue((self.remote / 'empty').is_dir())
        self.assertFalse((self.remote / 'notes.ipynb').exists())
        target = self.remote / 'weights.bin'
        self.assertEqual(target.read_bytes(), initial)
        await self.sync.flush()
        before = self.sync.sent, self.sync.received
        start = time.monotonic()
        for _ in range(5):
            await self.sync.flush()
        elapsed = (time.monotonic() - start) * 200
        self.assertEqual(before, (self.sync.sent, self.sync.received))
        changed = initial[:CHUNK] + b'x' * CHUNK + initial[2 * CHUNK:]
        (self.folder / '.editor-temp').write_bytes(changed)
        (self.folder / '.editor-temp').replace(checkpoint)
        await self.until(lambda: target.read_bytes() == changed)
        await self.until(lambda: self.vm.status == 'Synced')
        self.assertEqual(self.sync.sent - before[0], CHUNK)
        print(f'Warm file barrier: {elapsed:.1f} ms; unchanged payload: 0; changed upload: {self.sync.sent-before[0]} bytes')
        # Simulate another program on this VM, without executing any notebook cell.
        target.write_bytes(initial)
        (self.remote / 'answer.txt').write_text('from shell')
        await self.until(lambda: (self.folder / 'answer.txt').exists() and checkpoint.read_bytes() == initial)
        await self.until(lambda: self.vm.status == 'Synced')
        self.assertEqual((self.folder / 'answer.txt').read_text(), 'from shell')
        self.assertEqual(self.sync.received - before[1], CHUNK + len('from shell'))
        (self.remote / 'answer.txt').unlink()
        await self.until(lambda: not (self.folder / 'answer.txt').exists())
        (self.folder / 'empty').rmdir()
        await self.until(lambda: not (self.remote / 'empty').exists())

    async def test_replaced_local_root_cannot_propagate_deletions(self):
        (self.folder / 'kept').write_text('preserve')
        await self.sync.flush()
        self.folder.rename(self.folder.with_name('offline'))
        self.folder.mkdir()
        with self.assertRaisesRegex(UserError, 'replaced|unmounted'):
            await self.sync.flush(force=True)
        self.assertEqual((self.remote / 'kept').read_text(), 'preserve')
