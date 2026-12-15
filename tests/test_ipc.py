"""Exercise the actual private socket with mismatched and aliased launches."""

import asyncio
import json
from pathlib import Path
import unittest
from unittest.mock import AsyncMock

from jupyterlab_colab.ipc import Peer, frame, LIMIT
from jupyterlab_colab.transport import ColabError
from tests import test_runtime


class ControlTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_runtime.RuntimeTest.asyncSetUp
    make_manager = test_runtime.RuntimeTest.make_manager
    pending = test_runtime.RuntimeTest.pending
    confirm = test_runtime.RuntimeTest.confirm

    async def attach_first(self):
        task, key = await self.pending()
        self.confirm(key)
        env = await task
        peer = self.peer(env)
        await asyncio.to_thread(peer.request, 'attached', kernel_id='managed-one', session_id='session-one')
        return peer, env

    def peer(self, env):
        peer = Peer(env['COLAB_SOCKET'], env['COLAB_KERNEL'], env['COLAB_NONCE'])
        self.addCleanup(peer.close)
        return peer

    async def test_one_use_and_bounded_control(self):
        peer, env = await self.attach_first()
        self.assertEqual(Path(env['COLAB_SOCKET']).stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            frame({'invalid': 'x' * LIMIT})
        for nonce in ('wrong', env['COLAB_NONCE']):
            reader, writer = await asyncio.open_unix_connection(env['COLAB_SOCKET'])
            writer.write(frame({'kernel': 'one', 'nonce': nonce}))
            self.assertEqual(await asyncio.wait_for(reader.read(), 1), b'')
            writer.close()
            await writer.wait_closed()
        config = await asyncio.to_thread(peer.request, 'config')
        self.assertEqual(config['ids'], {'kernel_id': 'managed-one', 'session_id': 'session-one'})
        link = self.manager.control.links['one']
        link.send('interrupt')
        await asyncio.to_thread(peer.request, 'busy')
        self.assertEqual(peer.poll(), ['interrupt'])
        self.assertTrue(link.busy)
        await asyncio.to_thread(peer.request, 'idle')
        self.assertFalse(link.busy)
        self.assertNotIn(env['COLAB_NONCE'], self.manager.state_file.read_text())

    async def test_alias_or_refusal_requires_consent_and_preserves_first_kernel(self):
        await self.attach_first()
        m = self.manager
        for op, data in [('attached', dict(kernel_id='managed-one', session_id='session-two')), ('refused', {})]:
            env = await m.prepare('two', self.cwd, 'other.ipynb')
            peer = self.peer(env)
            notified = asyncio.Event()
            m.notify = notified.set
            task = asyncio.create_task(asyncio.to_thread(peer.request, op, **data))
            await asyncio.wait_for(notified.wait(), 1)
            request, = m.state()['requests']
            self.assertIn('billable', request['reason'])
            for action in ('claim', 'cancel'):
                m.resolve(request['id'], dict(action=action, browser='browser'))
            with self.assertRaisesRegex(ColabError, 'cancelled'):
                await task
            self.assertEqual(m.state()['runtimes'][0]['kernels'], ['one'])
            m.provider.allocate.assert_awaited_once()
            m.provider.stop.assert_not_awaited()

    async def test_explicit_second_vm_has_new_identity_and_independent_shutdown(self):
        peer, _ = await self.attach_first()
        m = self.manager
        second = self.peer(await m.prepare('two', self.cwd, 'second.ipynb'))
        notified = asyncio.Event()
        m.notify = notified.set
        task = asyncio.create_task(asyncio.to_thread(second.request, 'refused'))
        await asyncio.wait_for(notified.wait(), 1)
        key, = m.pending
        m.resolve(key, dict(action='claim', browser='browser'))
        m.provider.allocate = AsyncMock(return_value={'endpoint':'another', 'hardware':'T4', 'highRam':False})
        self.confirm(key)
        self.assertEqual(await task, {'retry':True})
        config = await asyncio.to_thread(second.request, 'config')
        self.assertEqual(config['endpoint'], 'another')
        self.assertEqual(config['ids'], {})
        await asyncio.to_thread(second.request, 'attached', kernel_id='two', session_id='remote-two')
        first = m.runtime_for('one')
        await asyncio.to_thread(peer.request, 'shutdown', restart=False, ok=True)
        await asyncio.gather(*m.finalizers)
        m.provider.stop.assert_awaited_once_with(first.name, 'private-endpoint')
        self.assertEqual(m.runtime_for('two').endpoint, 'another')
        persisted = json.loads(m.state_file.read_text())['runtimes']
        self.assertEqual([vm['endpoint'] for vm in persisted], ['another'])
