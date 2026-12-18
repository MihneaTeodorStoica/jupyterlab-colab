"""Opt-in FUSE tests on fresh, real Google Colab CPU assignments."""

import asyncio
import logging
import os
from pathlib import Path
import shutil
import tempfile
from textwrap import dedent
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from jupyter_client import AsyncMultiKernelManager

from jupyterlab_colab.errors import UserError
from jupyterlab_colab.runtime import RuntimeManager
from jupyterlab_colab.stream_daemon import BLOCK, MAX


def ready_to_launch():
    # This headless client supplies its own consent below. HTTP authorization
    # is covered by the server tests and is outside this suite's scope.
    return asyncio.sleep(0)


@unittest.skipUnless(os.environ.get('JUPYTERLAB_COLAB_LIVE') == '1',
                     'set JUPYTERLAB_COLAB_LIVE=1 to allocate real Colab runtimes')
class LiveStreamingTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        previous_log_level = logging.root.manager.disable
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, previous_log_level)
        self.base = Path(tempfile.mkdtemp(prefix='jlcolab-live-')).resolve()
        self.root = self.base / 'project'
        self.root.mkdir()
        self.manager = None
        self.addAsyncCleanup(self.cleanup)
        self.km = AsyncMultiKernelManager(connection_dir=str(self.base))
        self.km.colab_access = SimpleNamespace(require_launch=ready_to_launch)
        self.manager = self.km.colab_manager = RuntimeManager(
            SimpleNamespace(root_dir=self.root, kernel_manager=self.km))
        self.manager.connected('live-test')
        self.assertTrue(self.manager.provider.signed_in(), 'Sign in through JupyterLab Colab before running live tests.')
        for name in ('.hidden', 'credentials.json', 'sample.ipynb'):
            (self.root / name).write_text('synthetic excluded fixture')
        outside = self.base / 'outside.txt'
        outside.write_text('synthetic sibling fixture')
        (self.root / 'symlink.txt').symlink_to(outside)
        os.link(outside, self.root / 'hardlink.txt')
        os.mkfifo(self.root / 'fifo')
        (self.root / 'sample_module.py').write_text('value = 42\n')
        (self.root / 'untouched.bin').write_bytes(b'x' * (2 * MAX))
        (self.root / 'blocks.bin').write_bytes(b''.join(bytes([n]) * BLOCK for n in range(8)))
        (self.root / 'edit.txt').write_bytes(b'before')

    async def cleanup(self):
        if self.manager is None:
            shutil.rmtree(self.base)
            return
        try:
            for vm in list(self.manager.runtimes.values()):
                if vm.owned and vm.endpoint:
                    # Fixtures are disposable. Even if normal release failed,
                    # ask the provider to stop this exact, owned assignment.
                    await self.manager.release(vm, discard=True)
        finally:
            try:
                await self.manager.close()
            finally:
                if self.manager.runtimes:
                    self.fail(f'Colab release unverified. Recover the assignment from project {self.root}.')
                shutil.rmtree(self.base)

    async def start(self, *, writable):
        with patch.dict(os.environ, {
            'JUPYTERLAB_COLAB_STREAM_READONLY': str(int(not writable)),
            'JUPYTERLAB_COLAB_STREAM_WRITE': str(int(writable)),
        }):
            launch = asyncio.create_task(self.km.start_kernel(kernel_name='google-colab', cwd=str(self.root)))
            try:
                async with asyncio.timeout(30):
                    while not self.manager.pending and not launch.done():
                        await asyncio.sleep(.02)
                if launch.done():
                    await launch
                    self.fail('Kernel launch completed without project consent.')
                request, = self.manager.pending
                self.manager.resolve(request, dict(action='claim', browser='live-test'))
                self.manager.resolve(request, dict(action='connect', browser='live-test',
                                                   folder=str(self.root), hardware='CPU', highRam=False))
                self.kernel = await asyncio.wait_for(launch, 480)
            finally:
                if not launch.done():
                    launch.cancel()
                    await asyncio.gather(launch, return_exceptions=True)
        self.vm, = self.manager.runtimes.values()
        self.assertEqual(self.vm.hardware, 'CPU')
        self.client = self.km.get_kernel(self.kernel).client()
        self.client.start_channels()
        self.addCleanup(self.client.stop_channels)
        await self.client.wait_for_ready(timeout=30)

    async def messages(self, receive, parent):
        while True:
            message = await receive()
            if message['parent_header'].get('msg_id') == parent:
                yield message['msg_type'], message['content']

    async def reply(self, parent):
        async for _, content in self.messages(self.client.get_shell_msg, parent):
            return content

    async def idle(self, parent):
        async for kind, content in self.messages(self.client.get_iopub_msg, parent):
            if kind == 'status' and content['execution_state'] == 'idle':
                return

    async def cell(self, step, source):
        parent = self.client.execute(dedent(source), allow_stdin=False)
        try:
            async with asyncio.timeout(240):
                reply = await self.reply(parent)
                await self.idle(parent)
        except TimeoutError:
            self.fail(f'{step}: timed out waiting for the Colab kernel')
        if reply['status'] != 'ok':
            detail = self.vm.error or f"{reply.get('ename', reply['status'])}: {reply.get('evalue', '')}"
            self.fail(f'{step}: {detail}')

    async def check_mount(self, *, writable):
        await self.cell('mount, stat and exclusions', f'''
            import errno, os, time
            from pathlib import Path

            def expect_errno(expected, call):
                try:
                    call()
                except OSError as exc:
                    assert exc.errno == expected, (exc.errno, expected)
                else:
                    raise AssertionError(f'Expected errno {{expected}}')

            assert os.path.ismount(os.getcwd())
            assert os.stat('blocks.bin').st_size == {8 * BLOCK}
            assert {{'blocks.bin', 'sample_module.py', 'untouched.bin'}} <= set(os.listdir())
            for name in ('.hidden', 'credentials.json', 'sample.ipynb', 'symlink.txt', 'hardlink.txt', 'fifo'):
                assert name not in os.listdir(), name
                expect_errno(errno.ENOENT, lambda: os.stat(name))
        ''')
        self.sync = self.manager.syncs[self.vm.id]
        expected = 'Streaming (write-through)' if writable else 'Streaming (read-only)'
        self.assertEqual(self.vm.status, expected)
        self.assertTrue(self.sync.helper)
        self.assertNotEqual(self.sync.helper, self.vm.kernels[self.kernel]['kernel_id'])
        self.assertEqual((self.sync.sent, self.sync.received), (0, 0), 'mount and metadata must transfer no file data')
        await self.cell('project module import', '''
            import sample_module
            assert sample_module.value == 42
        ''')
        self.assertEqual(self.sync.sent, (self.root / 'sample_module.py').stat().st_size)

    async def normal_release(self):
        # RuntimeManager calls Provider.stop, which verifies that the exact
        # endpoint disappeared from Google's live assignment list.
        try:
            await self.manager.action(f'runtimes/{self.vm.id}/release', {})
        except UserError as exc:
            self.fail(f'Normal Colab release failed: {exc}')
        self.assertFalse(self.manager.runtimes)
        self.assertFalse(self.km.list_kernel_ids())
        self.assertTrue(self.sync.closed)
        self.assertIsNone(self.sync.process)

    async def test_readonly_cache_and_interrupt(self):
        await self.start(writable=False)
        await self.check_mount(writable=False)
        before = self.sync.sent
        await self.cell('cold range read', f'''
            blocks = os.open('blocks.bin', os.O_RDONLY)
            assert os.pread(blocks, 32, 0) == bytes(32)
        ''')
        self.assertEqual(self.sync.sent - before, BLOCK)
        before = self.sync.sent
        await self.cell('cached range read', '''
            assert os.pread(blocks, 32, 32) == bytes(32)
        ''')
        self.assertEqual(self.sync.sent, before)
        await self.cell('sequential read-ahead', f'''
            assert os.pread(blocks, 32, {BLOCK - 32}) == bytes(32)
            assert os.pread(blocks, 32, {BLOCK}) == bytes([1]) * 32
        ''')
        self.assertEqual(self.sync.sent - before, MAX)
        before = self.sync.sent
        await self.cell('prefetched range and read-only mutations', f'''
            assert os.pread(blocks, 32, {2 * BLOCK}) == bytes([2]) * 32
            os.close(blocks)
            expect_errno(errno.EROFS, lambda: Path('new.txt').write_bytes(b'bad'))
            expect_errno(errno.EROFS, lambda: Path('edit.txt').write_bytes(b'bad'))
            expect_errno(errno.EROFS, lambda: os.unlink('edit.txt'))
        ''')
        self.assertEqual(self.sync.sent, before)
        self.assertFalse((self.root / 'new.txt').exists())
        self.assertEqual((self.root / 'edit.txt').read_bytes(), b'before')
        await self.check_external_edit()
        await self.check_interrupt()
        await self.normal_release()

    async def check_external_edit(self):
        await self.cell('open version before external edit', '''
            stale = os.open('edit.txt', os.O_RDONLY)
            assert os.pread(stale, 6, 0) == b'before'
        ''')
        (self.root / 'edit.txt').write_bytes(b'locally replaced')
        await self.cell('stale handle and fresh reopen', '''
            time.sleep(.35)  # Beyond the daemon's metadata revalidation window.
            expect_errno(errno.ESTALE, lambda: os.pread(stale, 6, 0))
            os.close(stale)
            assert Path('edit.txt').read_bytes() == b'locally replaced'
        ''')

    async def check_interrupt(self):
        parent = self.client.execute('''
for _ in range(5):
    assert Path('edit.txt').read_bytes() == b'locally replaced'
print('stream reads completed', flush=True)
time.sleep(90)
''', allow_stdin=False)
        async with asyncio.timeout(60):
            async for kind, content in self.messages(self.client.get_iopub_msg, parent):
                if kind == 'status' and content['execution_state'] == 'idle':
                    self.fail('Cell stopped before reporting repeated reads from the active mount.')
                if kind == 'stream' and 'stream reads completed' in content['text']:
                    break
            await self.manager.action(f'runtimes/{self.vm.id}/interrupt', {})
            result = await self.reply(parent)
            self.assertEqual(result.get('ename'), 'KeyboardInterrupt')
            await self.idle(parent)
        await self.cell('read after interrupt', "assert Path('edit.txt').read_bytes() == b'locally replaced'")

    async def test_write_through_and_dirty_editor(self):
        await self.start(writable=True)
        await self.check_mount(writable=True)
        await self.cell('create and binary write', '''
            out = Path('output')
            out.mkdir()
            result = out / 'result.bin'
            assert result.write_bytes(bytes(range(256))) == 256
        ''')
        result = self.root / 'output/result.bin'
        self.assertEqual(result.read_bytes(), bytes(range(256)))
        self.assertEqual(self.sync.received, 256)
        await self.cell('range overwrite and append', r'''
            with result.open('rb', buffering=0) as reader:
                assert reader.read() == bytes(range(256))
                with result.open('r+b', buffering=0) as writer:
                    assert os.pwrite(writer.fileno(), b'XYZ', 1) == 3
                with result.open('ab', buffering=0) as writer:
                    assert writer.write(b'\x00tail') == 5
                reader.seek(0)
                assert reader.read() == b'\x00XYZ' + bytes(range(4, 256)) + b'\x00tail'
        ''')
        self.assertEqual(result.read_bytes(), b'\x00XYZ' + bytes(range(4, 256)) + b'\x00tail')
        await self.cell('truncate and rename without replacement', '''
            os.truncate(result, 4)
            expect_errno(errno.EEXIST, lambda: result.rename('edit.txt'))
            renamed = result.rename(out / 'renamed.bin')
            assert renamed.read_bytes() == bytes([0]) + b'XYZ'
        ''')
        renamed = result.with_name('renamed.bin')
        self.assertFalse(result.exists())
        self.assertEqual(renamed.read_bytes(), b'\x00XYZ')
        self.assertEqual((self.root / 'edit.txt').read_bytes(), b'before')

        await self.manager.action('editors', dict(browser='live-test', paths=['edit.txt']))
        await self.cell('protect dirty editor and deny excluded writes', '''
            with open('edit.txt', 'r+b', buffering=0) as writer:
                expect_errno(errno.EBUSY, lambda: writer.write(b'bad'))
            expect_errno(errno.ENOENT, lambda: Path('.new-secret').write_bytes(b'bad'))
        ''')
        self.assertEqual((self.root / 'edit.txt').read_bytes(), b'before')
        self.assertFalse((self.root / '.new-secret').exists())
        await self.manager.action('editors', dict(browser='live-test', paths=[]))
        await self.cell('open writer before local edit', "writer = open('edit.txt', 'r+b', buffering=0)")
        (self.root / 'edit.txt').write_bytes(b'local writer wins')
        await self.cell('reject stale write, unlink and rmdir', '''
            expect_errno(errno.ESTALE, lambda: writer.write(b'bad'))
            writer.close()
            assert Path('edit.txt').read_bytes() == b'local writer wins'
            renamed.unlink()
            out.rmdir()
        ''')
        self.assertEqual((self.root / 'edit.txt').read_bytes(), b'local writer wins')
        self.assertFalse(result.parent.exists())
        await self.normal_release()


if __name__ == '__main__':
    unittest.main()
