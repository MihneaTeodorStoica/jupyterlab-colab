"""Server-side view lifetimes, without real time, browsers, or provider calls."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call

from jupyterlab_colab.errors import UserError
from jupyterlab_colab.leases import Leases


class Clock:
    def __init__(self):
        self.now = 0
        self.events = []

    def later(self, delay, callback):
        handle = asyncio.get_running_loop().create_future()
        self.events.append((self.now + delay, handle, callback))
        return handle

    def fire(self, seconds):
        self.now += seconds
        events, self.events = self.events, []
        tasks = []
        for when, handle, callback in events:
            if when > self.now:
                self.events.append((when, handle, callback))
            elif not handle.cancelled():
                tasks.append(callback())
        return tasks

    async def advance(self, seconds):
        await asyncio.gather(*self.fire(seconds))


class LeaseTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = Clock()
        self.links = {name: SimpleNamespace(busy=False) for name in ('one', 'two')}
        self.sockets = {}
        self.manager = SimpleNamespace(
            browsers={'a', 'b'}, km=SimpleNamespace(_kernel_connections=self.sockets),
            control=SimpleNamespace(links=self.links), notify=Mock(), error='',
            runtime_for=self.runtime_for, terminal_for=self.terminal_for,
            close_kernel=AsyncMock(), close_terminal=AsyncMock(),
        )
        self.leases = Leases(self.manager, call_later=self.clock.later)
        self.addAsyncCleanup(self.leases.stop)

    def runtime_for(self, kernel):
        if kernel not in self.links:
            raise UserError('Unknown Colab kernel.')
        return self.links[kernel]

    def terminal_for(self, terminal, browser):
        if (terminal, browser) != ('tty', 'a'):
            raise UserError('Unknown Colab terminal.')
        return terminal

    def attach(self, ident, browser='a', kernel='one', kind='notebook', **changes):
        body = dict(browser=browser, widget=ident, kernel=kernel, terminal='', kind=kind)
        body.update(changes)
        return self.leases.attach(ident, body)

    def close(self, ident, browser='a', confirmed=False):
        return self.leases.close(ident, dict(browser=browser, confirmed=confirmed))

    def disconnect(self, browser):
        self.manager.browsers.discard(browser)
        self.leases.disconnected(browser)

    def reconnect(self, browser):
        self.manager.browsers.add(browser)
        self.leases.connected(browser)

    async def test_rejects_malformed_local_and_foreign_targets(self):
        for fields in (dict(widget=''), dict(kind='file'), dict(kernel='local'), dict(browser='absent'),
                       dict(kernel=''), dict(kernel=1), dict(extra=True), dict(terminal='tty'),
                       dict(kind='terminal', kernel='', terminal='tty', browser='b')):
            with self.subTest(fields=fields), self.assertRaises(UserError):
                await self.attach('bad', **fields)
        with self.assertRaises(UserError):
            await self.attach('', widget='ok')
        self.assertEqual(self.leases.views, {})
        self.manager.notify.assert_not_called()

    async def test_browser_lost_between_confirmation_and_session_response(self):
        self.leases.launched('one')
        self.leases.launched('two')
        await self.clock.advance(59)
        self.manager.close_kernel.assert_not_awaited()
        await self.attach('restored', kernel='two')
        await self.clock.advance(1)
        self.manager.close_kernel.assert_awaited_once_with('one')

    async def test_identity_collision_and_duplicate_close(self):
        await self.attach('id')
        await self.attach('id')
        self.manager.notify.assert_called_once()
        with self.assertRaises(UserError):
            await self.attach('id', browser='b')
        with self.assertRaises(UserError):
            await self.close('id', browser='b', confirmed=True)
        with self.assertRaises(UserError):
            await self.close('id', confirmed=1)
        await self.attach('new', widget='id')
        await self.close('id')
        self.manager.close_kernel.assert_not_awaited()
        await asyncio.gather(self.close('new'), self.close('new'))
        self.manager.close_kernel.assert_awaited_once_with('one')

    async def test_busy_last_view_only_and_independent_terminal(self):
        await self.attach('notebook')
        await self.attach('console', browser='b', kind='console')
        await self.attach('editor', kind='editor')
        await self.attach('other', kernel='two')
        await self.attach('shell', kernel='', kind='terminal', terminal='tty')
        self.links['one'].busy = True
        self.assertEqual(await self.close('notebook'), {})
        self.assertEqual(await self.close('editor'), {})
        self.assertEqual(await self.close('console', 'b'), {'busy': True})
        self.assertIn('console', self.leases.views)
        self.manager.close_kernel.assert_not_awaited()
        await self.close('console', 'b', confirmed=True)
        self.manager.close_kernel.assert_awaited_once_with('one')
        self.manager.close_terminal.assert_not_awaited()
        await self.close('shell')
        await self.close('shell')
        self.manager.close_terminal.assert_awaited_once_with('tty', 'a')
        self.assertEqual(set(self.leases.views), {'other'})

    async def test_new_view_during_busy_prompt_prevents_shutdown(self):
        await self.attach('old')
        self.links['one'].busy = True
        self.sockets['one'] = 1
        self.assertEqual(await self.close('old'), {'busy': True})
        await self.attach('new', browser='b')
        await self.close('old', confirmed=True)
        self.sockets.clear()
        await self.clock.advance(60)
        self.manager.close_kernel.assert_not_awaited()
        self.assertEqual(set(self.leases.views), {'new'})

    async def test_waits_for_last_explicit_client_not_just_widget_socket(self):
        await self.attach('notebook')
        self.sockets['one'] = 2
        self.links['one'].busy = True
        self.assertEqual(await self.close('notebook'), {})
        self.sockets['one'] = 1
        await self.clock.advance(1)
        self.manager.close_kernel.assert_not_awaited()
        self.sockets['one'] = 0
        await self.clock.advance(1)
        self.manager.close_kernel.assert_awaited_once_with('one')

    async def test_reattach_during_socket_drain_cancels_cleanup(self):
        await self.attach('first')
        self.sockets['one'] = 1
        await self.close('first')
        self.sockets.clear()
        pending = self.clock.fire(1)
        await self.attach('second', browser='b')
        await asyncio.gather(*pending)
        self.manager.close_kernel.assert_not_awaited()
        await self.close('second', 'b')
        self.manager.close_kernel.assert_awaited_once_with('one')

    async def test_reconnect_at_59_seconds_then_expire_at_60(self):
        await self.attach('a1')
        await self.attach('a2', kind='console')
        await self.attach('shell', kernel='', kind='terminal', terminal='tty')
        self.links['one'].busy = True
        self.disconnect('a')
        await self.clock.advance(59)
        self.reconnect('a')
        await self.attach('a1')
        await self.clock.advance(1)
        self.disconnect('a')
        await self.clock.advance(59)
        self.disconnect('a')
        self.manager.close_kernel.assert_not_awaited()
        self.manager.close_terminal.assert_not_awaited()
        await self.clock.advance(1)
        self.manager.close_kernel.assert_awaited_once_with('one')
        self.manager.close_terminal.assert_awaited_once_with('tty', 'a')
        self.assertEqual(self.leases.views, {})

    async def test_reload_replaces_only_disconnected_views_of_restored_kernel(self):
        await self.attach('old')
        await self.attach('other', kernel='two')
        self.disconnect('a')
        await self.clock.advance(59)
        await self.attach('restored', browser='b')
        await self.close('restored', browser='b')
        self.manager.close_kernel.assert_awaited_once_with('one')
        await self.clock.advance(1)
        self.assertEqual(self.manager.close_kernel.await_args_list, [call('one'), call('two')])

    async def test_expiry_never_removes_another_browsers_live_view(self):
        await self.attach('first')
        await self.attach('second', browser='b')
        self.disconnect('a')
        expired = self.clock.fire(60)
        self.reconnect('a')
        self.disconnect('a')
        await asyncio.gather(*expired)
        self.assertIn('first', self.leases.views)
        await self.clock.advance(60)
        self.assertEqual(set(self.leases.views), {'second'})
        self.manager.close_kernel.assert_not_awaited()

    async def test_retirement_cancels_network_and_socket_timers(self):
        await self.attach('first')
        await self.attach('next', kernel='two')
        await self.attach('shell', kernel='', kind='terminal', terminal='tty')
        self.sockets['one'] = 1
        await self.close('first')
        self.disconnect('a')
        self.leases.retire(kernel='one')
        self.leases.retire(kernel='two')
        self.leases.retire(terminal='tty')
        self.sockets.clear()
        await self.clock.advance(60)
        self.assertEqual(self.leases.views, {})
        self.manager.close_kernel.assert_not_awaited()
        self.manager.close_terminal.assert_not_awaited()

    async def test_stop_cancels_pending_timers_but_finishes_active_drain(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def drain(kernel):
            started.set()
            await finish.wait()

        self.manager.close_kernel.side_effect = drain
        await self.attach('first')
        await self.attach('second', browser='b', kernel='two')
        self.disconnect('a')
        await self.clock.advance(59)
        self.disconnect('b')
        running = self.clock.fire(1)
        try:
            await asyncio.wait_for(started.wait(), 1)
            stopping = asyncio.create_task(self.leases.stop())
            await asyncio.sleep(0)
            self.assertFalse(stopping.done())
        finally:
            finish.set()
        await asyncio.gather(stopping, *running)
        await self.clock.advance(60)
        self.manager.close_kernel.assert_awaited_once_with('one')

    async def test_failed_background_close_surfaces_recovery_without_retry(self):
        self.manager.close_kernel.side_effect = UserError('Release blocked — sync failed')
        await self.attach('first')
        self.disconnect('a')
        await self.clock.advance(60)
        await self.clock.advance(60)
        self.assertEqual(self.manager.error, 'Release blocked — sync failed')
        self.manager.close_kernel.assert_awaited_once_with('one')
