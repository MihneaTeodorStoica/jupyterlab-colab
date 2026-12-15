"""Consent and allocation invariants without Google or a browser."""

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from jupyterlab_colab.errors import UserError
from jupyterlab_colab.runtime import RuntimeManager, Uncertain


class RuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(self.root / '.config')))
        self.cwd = self.root / 'notebooks'
        self.cwd.mkdir()
        self.app = SimpleNamespace(root_dir=str(self.root), kernel_manager={})
        self.manager = self.make_manager()

    def make_manager(self):
        manager = RuntimeManager(self.app)
        self.addAsyncCleanup(manager.close)
        manager.notify = Mock()
        manager.provider = Mock(signed_in=Mock(return_value=True), environment=Mock(return_value={}),
                                allocate=AsyncMock(return_value={'endpoint': 'private-endpoint', 'hardware': 'T4', 'highRam': False}),
                                stop=AsyncMock())
        manager.connected('browser')
        return manager

    async def pending(self, kernel='one'):
        launch = asyncio.create_task(self.manager.prepare(kernel, self.cwd, 'notebook.ipynb'))
        await asyncio.sleep(0)
        record = self.manager.state()['requests'][-1]
        key = record['id']
        self.manager.resolve(key, dict(action='claim', browser='browser'))
        return launch, key

    def confirm(self, key):
        self.manager.resolve(key, dict(action='connect', browser='browser', folder=str(self.cwd), hardware='T4', highRam=False))

    async def test_account_lock_is_shared_between_project_roots(self):
        projects = []
        for name in ('first', 'second'):
            root = self.root / name
            root.mkdir()
            manager = RuntimeManager(SimpleNamespace(root_dir=root, kernel_manager={}))
            manager.notify = Mock()
            manager.provider.allocate = AsyncMock(return_value=dict(endpoint=name, hardware='CPU', highRam=False))
            manager.provider.stop = AsyncMock()
            self.addAsyncCleanup(manager.close)
            projects.append(manager)
        first, second = projects
        adc = first.provider.credentials
        with first.provider.changing_account():
            adc.write_text(json.dumps(dict(type='authorized_user', client_id='test', client_secret='test',
                                           refresh_token='test')))
            adc.chmod(0o600)
        self.assertTrue(second.state()['signedIn'])
        vm = await first.allocate(str(first.root), 'CPU', False)
        for action in ('login', 'logout'):
            with self.assertRaisesRegex(UserError, 'Another project is using'):
                await second.action(action, {})
        self.assertFalse(second.preferences)
        self.assertFalse(second.runtimes)
        await first.release(vm)
        await second.action('logout', {})
        self.assertFalse(first.state()['signedIn'])
        self.assertIn(str(first.root), first.preferences)

    async def test_cancel_expiry_duplicate_and_denial_do_not_allocate(self):
        m = self.manager
        self.assertFalse(m.private.exists())
        launch, key = await self.pending()
        m.connected('other')
        with self.assertRaises(UserError):
            m.resolve(key, dict(browser='other', action='cancel'))
        m.provider.signed_in.return_value = False
        with self.assertRaisesRegex(UserError, 'Sign in'):
            self.confirm(key)
        m.resolve(key, dict(action='cancel', browser='browser'))
        with self.assertRaises(UserError):
            self.confirm(key)
        with self.assertRaisesRegex(UserError, 'cancelled'):
            await launch
        m.timeout = .005
        with self.assertRaisesRegex(UserError, 'expired'):
            await m.prepare('kernel', self.cwd, None)
        self.assertFalse(m.pending)
        self.assertFalse(m.private.exists())
        m.provider.allocate.assert_not_awaited()

    async def test_simultaneous_consent_shares_vm_and_restores_preferences_only(self):
        m = self.manager
        one, a = await self.pending()
        two, b = await self.pending('two')
        self.confirm(a)
        self.confirm(b)
        first, second = await asyncio.gather(one, two)
        self.assertEqual(first['COLAB_SESSION'], second['COLAB_SESSION'])
        m.provider.allocate.assert_awaited_once()
        self.assertNotIn('private-endpoint', json.dumps(m.state()))
        self.assertEqual(m.state_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(m.private.stat().st_mode & 0o777, 0o700)
        vm, = m.runtimes.values()
        with self.assertRaises(UserError):
            await m.action('logout', {})
        task = asyncio.create_task(m.action(f'runtimes/{vm.id}/change', {}))
        await asyncio.sleep(0)
        record, = m.state()['requests']
        self.assertEqual(len(record['clients']), 2)
        for action in ('claim', 'cancel'):
            m.resolve(record['id'], dict(action=action, browser='browser'))
        self.assertEqual(await task, {})
        self.assertIs(m.runtimes[vm.id], vm)
        m.provider.stop.assert_not_awaited()
        await m.release(vm)
        await m.close()
        self.manager = self.make_manager()
        task, key = await self.pending()
        self.assertEqual(self.manager.state()['requests'][0]['folder'], str(self.cwd))
        self.manager.provider.allocate.assert_not_called()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertNotIn(key, self.manager.pending)

    async def test_recovery_never_stops_a_replacement_endpoint(self):
        task, key = await self.pending()
        self.confirm(key)
        await task
        with self.assertRaisesRegex(UserError, 'another server'):
            RuntimeManager(self.app)
        # A crash leaves a journal, unlike an orderly shutdown.
        self.manager.provider.stop.side_effect = UserError('Provider offline')
        await self.manager.close()
        other = self.make_manager()
        other.provider.lookup = AsyncMock(return_value={'endpoint': 'someone-else'})
        await other.recovery
        vm, = other.runtimes.values()
        with self.assertRaisesRegex(UserError, 'not owned'):
            await other.release(vm)
        other.provider.stop.assert_not_awaited()

    async def test_server_close_cancels_pending_launch(self):
        task, _ = await self.pending()
        await self.manager.close()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.manager.provider.allocate.assert_not_called()

    async def test_uncertain_assignment_blocks_reallocation(self):
        m = self.manager
        m.provider.allocate.side_effect = Uncertain('timed out')
        launch, key = await self.pending()
        self.confirm(key)
        with self.assertRaises(Uncertain):
            await launch
        with self.assertRaisesRegex(UserError, 'previous assignment'):
            await m.prepare('two', self.cwd, None)
        m.provider.allocate.assert_awaited_once()
        self.assertEqual(m.state()['runtimes'][0]['status'], 'Recovery required')
