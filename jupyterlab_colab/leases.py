"""Track Colab widgets separately from Jupyter kernel WebSocket connections."""

import asyncio

from .errors import UserError


class Leases:
    def __init__(self, manager, *, call_later=None):
        self.manager = manager
        self.views = {}
        self._later = call_later
        self._timers = {}
        self._running = set()
        self._stopping = False

    def _check(self, ident, browser):
        if self._stopping or not ident.strip() or not browser.strip() or browser not in self.manager.browsers:
            raise UserError('Reconnect to JupyterLab before changing Colab views.')
        view = self.views.get(ident)
        if view and view['browser'] != browser:
            raise UserError('This Colab view belongs to another browser.')
        return view

    async def attach(self, ident, body):
        from .runtime import schema

        schema(body, browser=str, widget=str, kernel=str, terminal=str, kind=str)
        browser, widget = body['browser'], body['widget']
        current = self._check(ident, browser)
        if current == body:
            return {}
        if current or not widget.strip():
            raise UserError('Invalid Colab view identity.')
        kernel, terminal = body['kernel'], body['terminal']
        if body['kind'] == 'terminal' and terminal.strip() and not kernel:
            self.manager.terminal_for(terminal, browser)
            target = 'terminal'
        elif body['kind'] in ('notebook', 'console', 'editor') and kernel.strip() and not terminal:
            self.manager.runtime_for(kernel)
            self._cancel(('kernel', kernel))
            target = 'kernel'
        else:
            raise UserError('Invalid Colab view target.')

        # A reload can change both the browser UUID and the widget ID. Supersede
        # only disconnected owners of this target, never a second live browser.
        for old in [key for key, view in self.views.items() if view[target] == body[target] and (
                view['browser'] not in self.manager.browsers or
                (view['browser'] == browser and view['widget'] == widget))]:
            self._forget(old)
        self.views[ident] = body
        self.manager.notify()
        return {}

    async def close(self, ident, body):
        from .runtime import schema

        schema(body, browser=str, confirmed=bool)
        if not self._check(ident, body['browser']):
            return {}
        return await self._detach(ident, body['confirmed'])

    async def _detach(self, ident, confirmed):
        view = self.views[ident]
        kernel = view['kernel']
        target = 'kernel' if kernel else 'terminal'
        last = not any(key != ident and other[target] == view[target] for key, other in self.views.items())
        if last and kernel and not confirmed and self._connections(kernel) <= 1:
            link = self.manager.control.links.get(kernel)
            if link and link.busy:
                return {'busy': True}

        self._forget(ident)
        self.manager.notify()
        if last:
            if kernel:
                await self._close_kernel(kernel)
            else:
                await self.manager.close_terminal(view['terminal'], view['browser'])
        return {}

    def _connections(self, kernel):
        return self.manager.km._kernel_connections.get(kernel, 0)

    async def _close_kernel(self, kernel):
        if any(view['kernel'] == kernel for view in self.views.values()):
            return
        # The closing widget's socket can drain before or after its POST. Even
        # one remaining socket could be a separate, untracked Jupyter client.
        if self._connections(kernel):
            self._schedule(('kernel', kernel), 1)
            return
        self.manager.runtime_for(kernel)
        await self.manager.close_kernel(kernel)

    def _forget(self, ident):
        del self.views[ident]
        self._cancel(('view', ident))

    def retire(self, *, kernel='', terminal=''):
        if kernel:
            self._cancel(('kernel', kernel))
        retired = [key for key, view in self.views.items() if
                   (kernel and view['kernel'] == kernel) or (terminal and view['terminal'] == terminal)]
        for ident in retired:
            self._forget(ident)
        if retired:
            self.manager.notify()

    def launched(self, kernel):
        # The browser can disappear after consent but before the new session
        # reaches its first widget. A restart retains the existing view leases.
        if not any(view['kernel'] == kernel for view in self.views.values()):
            self._schedule(('kernel', kernel), 60)

    def connected(self, browser):
        for ident, view in self.views.items():
            if view['browser'] == browser:
                self._cancel(('view', ident))

    def disconnected(self, browser):
        for ident, view in self.views.items():
            if view['browser'] == browser:
                self._schedule(('view', ident), 60)

    def _cancel(self, key):
        timer = self._timers.pop(key, None)
        if timer is not None:
            timer.cancel()

    def _schedule(self, key, seconds):
        if key in self._timers or self._stopping:
            return

        def start():
            task = asyncio.create_task(self._expired(key, timer))
            self._running.add(task)
            task.add_done_callback(self._running.discard)
            return task

        later = self._later or asyncio.get_running_loop().call_later
        timer = self._timers[key] = later(seconds, start)

    async def _expired(self, key, timer):
        # A reconnect or retirement can run after the timer fired but before
        # this task got its turn, even followed by another disconnect.
        if self._timers.get(key) is not timer:
            return
        del self._timers[key]
        kind, ident = key
        try:
            if kind == 'kernel':
                await self._close_kernel(ident)
            elif self.views[ident]['browser'] not in self.manager.browsers:
                await self._detach(ident, confirmed=True)
        except UserError as exc:
            self.manager.error = str(exc)
            self.manager.notify()

    async def stop(self):
        self._stopping = True
        for timer in self._timers.values():
            timer.cancel()
        self._timers.clear()
        if self._running:
            await asyncio.gather(*self._running)
