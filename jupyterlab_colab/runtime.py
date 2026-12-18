"""Consent, assignment ownership and workspace state for one local server."""

import asyncio
import fcntl
import json
import os
import secrets
import tempfile
import uuid
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .coordinator import Coordinator, key as workspace_key
from .errors import UserError
from .grants import Private
from .ipc import Control
from .leases import Leases
from .provider import Provider, Uncertain, options, validate


def remote_directory(vm):
    return Path('/content') / ('colab-project-' + workspace_key(vm.folder))


class FinalSyncError(UserError):
    """The assignment can still contain the only copy of a file."""


@dataclass
class Runtime:
    id: str
    folder: str
    hardware: str
    highRam: bool
    endpoint: str = ''
    generation: str = ''
    kernels: dict = field(default_factory=dict)
    status: str = 'Connecting'
    error: str = ''
    owned: bool = True
    streaming: bool = False
    stream_install: bool = False
    stream_write: bool = False

    @property
    def name(self):
        return 'lab-' + self.id


@dataclass
class Pending:
    data: dict
    future: asyncio.Future
    owner: str = ''


def schema(body, **fields):
    if body.keys() != fields.keys() or any(type(body[k]) is not t for k, t in fields.items()):
        raise UserError('Invalid Colab request.')


class RuntimeManager:
    timeout = 300

    def __init__(self, serverapp):
        self.km = serverapp.kernel_manager
        self.root = Path(serverapp.root_dir).resolve(strict=True)
        self.grants = Private(self.root)
        self.private = self.root / '.jupyterlab-colab'
        self.provider = Provider(self.private)
        self.pending = {}
        self.runtimes = {}
        self.preferences = {}
        self.browsers = set()
        self.locks = defaultdict(asyncio.Lock)
        self.control = Control(self)
        self.leases = Leases(self)
        self.stopping = set()
        self.finalizers = set()
        self.transfers = defaultdict(asyncio.Lock)
        self.syncs = {}
        self.editors = {}
        self.terminals = defaultdict(dict)
        self.detached = {}
        self.account = asyncio.Lock()
        self.notify = self._publish
        self.lock = None
        self.closed = False
        self.recovery = None
        self.error = ''
        self.state_file = self.private / 'assignments.json'
        if self.private.exists() or self.private.is_symlink():
            self.open()

    def _publish(self):
        # The HTTP adapter replaces this callback when it installs its handlers.
        self.km.log.debug('Colab: %s assignments, %s pending', len(self.runtimes), len(self.pending))

    def open(self):
        self.grants.ensure()
        if self.lock is not None:
            return
        fd = os.open(self.private, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if self.state_file.exists():
                with os.fdopen(os.open(self.state_file, os.O_RDONLY | os.O_NOFOLLOW)) as src:
                    state = json.load(src)
                self.preferences = state['preferences']
                for record in state['runtimes']:
                    vm = Runtime(**record)
                    vm.status = 'Recovery required'
                    vm.error = 'Check this previous assignment before reconnecting. Compute may still be in use.'
                    self.runtimes[vm.id] = vm
        except (OSError, KeyError, TypeError, ValueError):
            os.close(fd)
            raise UserError('Private state is unreadable or in use by another server.') from None
        self.lock = fd
        if self.runtimes and self.provider.signed_in():
            try:
                self.provider.hold_account()
            except UserError:
                os.close(fd)
                self.lock = None
                raise

    def save(self):
        state = {'preferences': self.preferences, 'runtimes': [asdict(v) for v in self.runtimes.values()]}
        with tempfile.NamedTemporaryFile(mode='w', dir=self.private, delete=False) as out:
            json.dump(state, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(out.name, self.state_file)
        os.fsync(self.lock)
        if not self.runtimes:
            self.provider.release_account()
        self.notify()

    def public(self, vm):
        sync = self.syncs.get(vm.id)
        versions = sync.versions if sync else {}
        return dict(id=vm.id, folder=vm.folder, hardware=vm.hardware, highRam=vm.highRam,
                    directory=str(remote_directory(vm)), relative=os.path.relpath(vm.folder, self.root).removeprefix('./') if Path(vm.folder) != self.root else '',
                    kernels=list(vm.kernels), terminals=list(self.terminals.get(vm.id, {})), status=vm.status, error=vm.error,
                    clients=[k['document'] for k in vm.kernels.values()] + [
                        'Terminal: ' + t['cwd'] for t in self.terminals.get(vm.id, {}).values()
                    ], conflicts=list(versions),
                    versions=versions, progress=sync.progress if sync else '')

    def state(self):
        return dict(signedIn=self.provider.signed_in(), options=options(), error=self.error,
                    runtimes=[self.public(v) for v in self.runtimes.values()],
                    views=[dict(id=ident, **view) for ident, view in self.leases.views.items()],
                    busy=[k for k, link in self.control.links.items() if link.busy],
                    requests=[p.data for p in self.pending.values() if not p.future.done()])

    def connected(self, browser):
        self.browsers.add(browser)
        self.leases.connected(browser)
        if self.recovery is None and any(v.status == 'Recovery required' for v in self.runtimes.values()):
            self.recovery = asyncio.create_task(self.reconcile())
 
    async def reconcile(self):
        for vm in list(self.runtimes.values()):
            async with self.locks[vm.folder]:
                if vm.id not in self.runtimes or vm.status != 'Recovery required':
                    continue
                try:
                    info = await self.provider.lookup(vm.name)
                except UserError as exc:
                    vm.error = str(exc)
                else:
                    if not info:
                        vm.error = 'Assignment not found. Verify the runtime in Google Colab before discarding recovery state.'
                    elif vm.endpoint and info['endpoint'] != vm.endpoint:
                        vm.owned = False
                        vm.error = 'The assignment changed. This server cannot stop its replacement.'
                    else:
                        vm.endpoint = info['endpoint']
                        vm.hardware, vm.highRam = info['hardware'], info['highRam']
                        vm.error = 'An earlier server left this runtime running. Compute units may still be in use.'
                self.save()

    def disconnected(self, browser):
        self.browsers.discard(browser)
        self.leases.disconnected(browser)
        self.editors.pop(browser, None)
        for p in self.pending.values():
            if p.owner == browser:
                p.owner = ''
        self.notify()

    async def consent(self, kernel, cwd, document, reason='Connect', vm=None):
        folders = self.grants.folders(cwd)
        folder = next((f for f in folders if f in self.preferences), folders[0])
        hardware, high_ram = self.preferences.get(folder, ('T4', False))
        clients = []
        if vm:
            folders = [vm.folder]
            folder = vm.folder
            hardware, high_ram = vm.hardware, vm.highRam
            clients = self.public(vm)['clients']
        if reason == 'Connect' and (os.environ.get('JUPYTERLAB_COLAB_STREAM_READONLY') == '1' or
                                    os.environ.get('JUPYTERLAB_COLAB_STREAM_WRITE') == '1'):
            if os.environ.get('JUPYTERLAB_COLAB_STREAM_WRITE') == '1':
                reason = 'Experimental write-through streaming: remote code can directly modify or delete your local project files.'
            else:
                reason = 'Experimental streaming: read-only local files; file writes will fail.'
            if os.environ.get('JUPYTERLAB_COLAB_STREAM_INSTALL') == '1':
                reason += ' Install mfusepy on the remote runtime if missing.'
        key = secrets.token_urlsafe(24)
        data = dict(id=key, kernel=kernel, document=document, folders=folders, folder=folder,
                    hardware=hardware, highRam=high_ram, clients=clients, reason=reason)
        request = Pending(data, asyncio.get_running_loop().create_future())
        self.pending[key] = request
        self.notify()
        try:
            return await asyncio.wait_for(request.future, self.timeout)
        except TimeoutError:
            raise UserError('Colab connection expired. Select the kernel again to retry.') from None
        finally:
            self.pending.pop(key, None)
            self.notify()

    def resolve(self, key, body):
        p = self.pending.get(key)
        if p is None or p.future.done():
            raise UserError('This request has expired.')
        browser = body.get('browser')
        if not isinstance(browser, str) or browser not in self.browsers or p.owner not in ('', browser):
            raise UserError('Another view owns this request.')
        action = body.get('action')
        if action == 'claim':
            schema(body, action=str, browser=str)
            p.owner = browser
            return {}
        if p.owner != browser:
            raise UserError('Claim this request first.')
        if action == 'cancel':
            schema(body, action=str, browser=str)
            if p.data['reason'] == 'Change Runtime':
                p.future.set_result(None)
            else:
                p.future.set_exception(UserError('Colab connection cancelled. Select the kernel again to retry.'))
        elif action == 'connect':
            schema(body, action=str, browser=str, folder=str, hardware=str, highRam=bool)
            if not self.provider.signed_in():
                raise UserError('Sign in with Google first.')
            if body['folder'] not in p.data['folders']:
                raise UserError('Choose a listed folder.')
            validate(body['hardware'], body['highRam'])
            p.future.set_result((body['folder'], body['hardware'], body['highRam']))
        else:
            raise UserError('Unknown consent action.')
        return {}

    async def action(self, route, body):
        match route.split('/'):
            case ['views', ident, 'attach']:
                return await self.leases.attach(ident, body)
            case ['views', ident, 'close']:
                return await self.leases.close(ident, body)
            case ['terminals']:
                schema(body, cwd=str, kernel=str, runtime=str, browser=str)
                return await self.terminal(**body)
            case ['editors']:
                schema(body, browser=str, paths=list)
                if body['browser'] not in self.browsers or not all(isinstance(p, str) for p in body['paths']):
                    raise UserError('Invalid editor registration.')
                self.editors[body['browser']] = {self.root / p for p in body['paths']}
                for sync in tuple(self.syncs.values()):
                    if getattr(sync.vm, 'stream_write', False):
                        await sync.protect()
                return {}
            case ['requests', key, 'resolve']:
                return self.resolve(key, body)
            case ['login' | 'logout' | 'usage']:
                schema(body)
                async with self.account:
                    self.open()
                    if route == 'usage':
                        return {'usage': await self.provider.usage()}
                    if self.runtimes and (route != 'login' or self.provider.signed_in()):
                        raise UserError('Release all Colab runtimes before changing accounts.')
                    with self.provider.changing_account():
                        if route == 'login':
                            await self.provider.login()
                        else:
                            await self.provider.logout()
                    if self.runtimes:
                        self.provider.hold_account()
                        await self.reconcile()
                    self.notify()
            case ['runtimes', key, op] if key in self.runtimes:
                vm = self.runtimes[key]
                if op == 'discard':
                    schema(body, confirm=bool)
                    if not body['confirm'] or vm.status not in ('Release blocked', 'Recovery required', 'Release blocked — sync failed'):
                        raise UserError('Explicit confirmation is required to discard an unrecovered assignment.')
                    async with self.locks[vm.folder]:
                        await self.release(vm, discard=True)
                    return {}
                if op == 'resolve':
                    schema(body, path=str, choice=str)
                    if body['choice'] not in ('local', 'remote', 'both'):
                        raise UserError('Choose a conflict resolution.')
                    await self.coordinator(vm).flush(resolution=body, terminal=self.needs_helper(vm))
                    return {}
                schema(body)
                if op == 'sync':
                    if not await self.coordinator(vm).flush(force=True, terminal=self.needs_helper(vm)):
                        raise UserError('File sync pending. Wait for the runtime to become idle.')
                elif op == 'cancel':
                    self.coordinator(vm).cancel()
                elif op == 'change':
                    choice = await self.consent('', Path(vm.folder), vm.folder, 'Change Runtime', vm)
                    if choice is None:
                        return {}
                    async with self.locks[vm.folder]:
                        await self.release(vm)
                        await self.allocate(*choice)
                elif op == 'release':
                    async with self.locks[vm.folder]:
                        await self.release(vm)
                elif op == 'interrupt':
                    for kernel in list(vm.kernels):
                        await self.km.interrupt_kernel(kernel)
                else:
                    raise UserError('Unknown runtime action.')
            case _:
                raise UserError('Unknown Colab resource.')
        return {}

    def containing(self, cwd):
        return [v for v in self.runtimes.values() if cwd.is_relative_to(v.folder)]

    async def select(self, kernel, cwd, document):
        if self.closed:
            raise UserError('The server is stopping.')
        folders = self.grants.folders(cwd)
        live = self.containing(cwd)
        if live:
            vm = next((v for v in live if kernel in v.kernels), live[0])
            if vm.folder not in folders or vm.status == 'Recovery required':
                raise UserError('Review the previous assignment in Manage Runtimes.')
            folder, hardware, high_ram = vm.folder, vm.hardware, vm.highRam
        else:
            folder, hardware, high_ram = await self.consent(kernel, cwd, document)
        async with self.locks[folder]:
            self.grants.validate(cwd, folder)
            if self.closed:
                raise UserError('The server is stopping.')
            live = self.containing(cwd)
            if live:
                vm = next((v for v in live if kernel in v.kernels), live[0])
                if vm.folder != folder or not vm.endpoint or vm.error and kernel not in vm.kernels:
                    raise UserError('Check the existing workspace in Manage Runtimes.')
                return vm
            if any(Path(v.folder).is_relative_to(folder) or Path(folder).is_relative_to(v.folder)
                   for v in self.runtimes.values()):
                raise UserError('A live mirror overlaps this folder. Release it first.')
            return await self.allocate(folder, hardware, high_ram)

    async def allocate(self, folder, hardware, high_ram):
        self.open()
        if not self.provider.signed_in() or self.account.locked():
            raise UserError('Sign in before connecting.')
        self.provider.hold_account()
        vm = Runtime(uuid.uuid4().hex, folder, hardware, high_ram,
                     streaming=(os.environ.get('JUPYTERLAB_COLAB_STREAM_READONLY') == '1' or
                                os.environ.get('JUPYTERLAB_COLAB_STREAM_WRITE') == '1'),
                     stream_install=os.environ.get('JUPYTERLAB_COLAB_STREAM_INSTALL') == '1',
                     stream_write=os.environ.get('JUPYTERLAB_COLAB_STREAM_WRITE') == '1')
        self.runtimes[vm.id] = vm
        self.preferences[folder] = (hardware, high_ram)
        self.save()
        try:
            info = await self.provider.allocate(vm.name, hardware, high_ram)
        except (Uncertain, asyncio.CancelledError):
            vm.status = 'Recovery required'
            vm.error = 'Allocation uncertain. Check the assignment before retrying.'
            self.save()
            raise
        except UserError as exc:
            self.runtimes.pop(vm.id)
            self.error = str(exc)
            self.save()
            raise
        vm.endpoint = info['endpoint']
        vm.hardware, vm.highRam = info['hardware'], info['highRam']
        vm.status = 'Pending'
        self.error = ''
        self.save()
        return vm

    async def prepare(self, kernel, cwd, hint):
        cwd = Path(cwd or self.root)
        document = (cwd / Path(hint).name if hint else cwd).relative_to(self.root).as_posix()
        vm = await self.select(kernel, cwd, document)
        entry = vm.kernels.setdefault(kernel, {})
        entry.update(document=document, cwd=cwd.relative_to(vm.folder).as_posix())
        env = await self.control.register(kernel)
        self.save()
        return self.provider.environment() | env | dict(COLAB_SESSION=vm.name, COLAB_PROJECT_ROOT=str(self.root),
                                                       COLAB_WORKSPACE=vm.folder)

    def coordinator(self, vm):
        if vm.id not in self.syncs:
            self.syncs[vm.id] = Coordinator(self, vm)
        return self.syncs[vm.id]

    def runtime_for(self, kernel):
        for vm in self.runtimes.values():
            if kernel in vm.kernels:
                return vm
        raise UserError('This kernel is no longer attached.')

    async def alternative(self, vm, kernel):
        record = vm.kernels[kernel]
        if not any(k != kernel and 'kernel_id' in r for k, r in vm.kernels.items()):
            raise UserError('Colab refused this kernel. Check the runtime and your account limits.')
        reason = 'Colab cannot open a separate kernel on this VM. Connect to another billable VM?'
        try:
            choice = await self.consent(kernel, Path(vm.folder), record['document'], reason, vm)
            async with self.locks[vm.folder]:
                if self.runtime_for(kernel) is not vm:
                    raise UserError('The original runtime closed.')
                replacement = await self.allocate(*choice)
                replacement.kernels[kernel] = {k: record[k] for k in ('document', 'cwd')}
                del vm.kernels[kernel]
                self.save()
        except (UserError, asyncio.CancelledError):
            vm.kernels.pop(kernel, None)
            self.save()
            raise
        return {'retry': True}

    async def message(self, kernel, link, op, data):
        if self.control.links.get(kernel) is not link:
            raise UserError('This launch has expired.')
        vm = self.runtime_for(kernel)
        entry = vm.kernels[kernel]
        if op == 'config':
            schema(data)
            return dict(name=vm.name, endpoint=vm.endpoint, folder=vm.folder, private=str(self.private),
                        key=workspace_key(vm.folder),
                        cwd='' if entry['cwd'] == '.' else entry['cwd'],
                        ids={k: entry[k] for k in ('kernel_id', 'session_id') if k in entry})
        if op == 'refused':
            schema(data)
            return await self.alternative(vm, kernel)
        if op == 'attached':
            schema(data, kernel_id=str, session_id=str)
            if link.ready.done() or not all(0 < len(s) <= 256 for s in data.values()):
                raise UserError('Invalid managed kernel identity.')
            if (vm.id in self.syncs and self.syncs[vm.id].helper == data['kernel_id']) or any(
                    k != kernel and r.get('kernel_id') == data['kernel_id'] for k, r in vm.kernels.items()):
                return await self.alternative(vm, kernel)
            entry.update(data)
            self.leases.launched(kernel)
            vm.status, vm.error = 'Pending', ''
            self.save()
            link.ready.set_result(None)
        elif op == 'sync':
            schema(data)
            if not await self.coordinator(vm).flush(current=kernel):
                raise UserError('File sync pending. Wait for the runtime to become idle.')
        elif op in ('busy', 'idle'):
            schema(data)
            link.busy = op == 'busy'
            if not link.busy and vm.id in self.syncs and self.syncs[vm.id].pending:
                self.syncs[vm.id].schedule()
            self.notify()
        elif op == 'drained':
            schema(data, ok=bool)
            link.clean = data['ok']
            link.drained.set()
        elif op == 'shutdown':
            schema(data, restart=bool, ok=bool)
            link.shutdown_ok, link.restarting = data['ok'], data['restart']
            if data['ok'] and not data['restart']:
                vm.kernels.pop(kernel)
                self.leases.retire(kernel=kernel)
                if kernel not in self.stopping:
                    # Native Jupyter shutdown bypasses widget disposal. Do not
                    # block the bridge's shutdown reply on another IPC operation.
                    self.control.links.pop(kernel, None)
                    task = asyncio.create_task(self.after_shutdown(vm))
                    self.finalizers.add(task)
                    task.add_done_callback(self.finalizers.discard)
            if not data['ok']:
                vm.error = 'Kernel shutdown failed. Check Manage Runtimes before retrying.'
            self.save()
        elif op == 'failed':
            schema(data)
            vm.status, vm.error = 'Disconnected', 'Colab disconnected. No cell was replayed.'
            self.save()
        else:
            raise UserError('Unknown bridge operation.')
        return {}

    def lost(self, kernel, link):
        if self.closed or link.shutdown_ok:
            return
        for vm in self.runtimes.values():
            if kernel in vm.kernels:
                vm.status = 'Disconnected'
                vm.error = 'The kernel disconnected. Check files and restart the kernel. No cell was replayed.'
                self.save()
                break

    async def startup_failed(self, kernel):
        self.control.links.pop(kernel, None)
        for vm in self.runtimes.values():
            if kernel in vm.kernels and 'kernel_id' not in vm.kernels[kernel]:
                del vm.kernels[kernel]
                if not vm.kernels:
                    vm.status = 'Disconnected'
                    vm.error = 'No kernel attached. Release the runtime to stop compute usage.'
                self.save()
                break

    async def terminal(self, cwd, kernel, runtime, browser):
        from .terminal import Shell

        if browser not in self.browsers or Path(cwd).is_absolute() or '..' in Path(cwd).parts:
            raise UserError('Select a local launcher folder.')
        directory = self.root / cwd
        if kernel:
            vm = self.runtime_for(kernel)
            directory = Path(vm.folder) / vm.kernels[kernel]['cwd']
        else:
            self.grants.folders(directory)
            candidates = self.containing(directory)
            if runtime:
                vm = self.runtimes.get(runtime)
                if vm not in candidates:
                    raise UserError('Select a runtime for this workspace.')
            elif len(candidates) > 1:
                return {'choices': [v.id for v in candidates]}
            else:
                vm = await self.select('', directory, f'Colab Terminal · {cwd or self.root.name}')

        async with self.locks[vm.folder]:
            self.grants.validate(directory, vm.folder)
            if vm.id not in self.runtimes or vm.status in ('Releasing', 'Recovery required'):
                raise UserError('Check the assignment in Manage Runtimes.')
            sync = self.coordinator(vm)

            async def submit():
                if vm.id not in self.runtimes or vm.status == 'Releasing':
                    raise UserError('This assignment is closing.')
                if not await sync.flush(terminal=True):
                    raise UserError('File sync pending. Wait for the notebook to become idle before submitting.')

            relative = directory.relative_to(vm.folder)
            proxy = await self.provider.proxy(vm.name, vm.endpoint)
            await submit()
            shell = Shell(proxy, str(remote_directory(vm) / relative), submit)
            try:
                await shell.start()
            except UserError:
                await shell.close()
                if not self.terminals.get(vm.id):
                    if vm.kernels:
                        await sync.flush(terminal=False)
                    else:
                        await self.release(vm)
                raise
            ident = uuid.uuid4().hex
            self.terminals[vm.id][ident] = dict(shell=shell, browser=browser, cwd=str(directory))
            self.terminal_disconnected(ident, browser)
            self.notify()
            return {'id': ident}

    def terminal_for(self, ident, browser):
        for entries in self.terminals.values():
            if ident in entries and entries[ident]['browser'] == browser:
                timer = self.detached.pop(ident, None)
                if timer:
                    timer.cancel()
                return entries[ident]['shell']
        raise UserError('This terminal is no longer available.')

    def terminal_disconnected(self, ident, browser):
        if not self.closed and ident not in self.detached and any(ident in entries for entries in self.terminals.values()):
            self.detached[ident] = asyncio.get_running_loop().call_later(
                60, lambda: asyncio.create_task(self.close_terminal(ident, browser)))

    def needs_helper(self, vm):
        return bool(self.terminals.get(vm.id)) or not any(
            k in self.control.links and self.control.links[k].writer for k in vm.kernels
        )

    async def close_terminal(self, ident, browser):
        for key, entries in list(self.terminals.items()):
            if ident not in entries or entries[ident]['browser'] != browser:
                continue
            vm = self.runtimes[key]
            async with self.locks[vm.folder]:
                if ident not in entries:
                    return
                shell = self.terminal_for(ident, browser)
                await shell.close()
                del entries[ident]
                self.leases.retire(terminal=ident)
                if not entries:
                    if not vm.kernels:
                        await self.release(vm)
                    else:
                        await self.coordinator(vm).flush(terminal=False)
                self.notify()
            return

    async def after_shutdown(self, vm):
        async with self.locks[vm.folder]:
            if self.closed or vm.id not in self.runtimes or vm.kernels:
                return
            try:
                if self.terminals.get(vm.id):
                    await self.coordinator(vm).flush(terminal=True)
                else:
                    await self.release(vm)
            except UserError:
                # The failed operation has published its recovery action.
                return

    async def close_kernel(self, kernel):
        vm = self.runtime_for(kernel)
        async with self.locks[vm.folder]:
            if (kernel not in vm.kernels or any(v['kernel'] == kernel for v in self.leases.views.values())
                    or getattr(self.km, '_kernel_connections', {}).get(kernel, 0)):
                return
            if len(vm.kernels) == 1 and not self.terminals.get(vm.id):
                await self.release(vm)
                return
            try:
                await self.shutdown(vm, kernel)
                if not vm.kernels:
                    # A quota-limited VM may have used this notebook as its
                    # file channel. Acquire a replacement before the next input.
                    await self.coordinator(vm).flush(terminal=True)
            except UserError as exc:
                self.block(vm, exc)
                raise

    def block(self, vm, error):
        vm.status = 'Release blocked — sync failed' if isinstance(error, FinalSyncError) else 'Release blocked'
        vm.error = f'{error} Compute may still be in use. Check Manage Runtimes before retrying.'
        self.save()

    async def close_sync(self, vm, discard):
        sync = self.syncs.pop(vm.id, None)
        if sync:
            try:
                await sync.close()
            except UserError:
                if not discard:
                    raise

    async def shutdown(self, vm, kernel, discard=False):
        link = self.control.links.get(kernel)
        if kernel not in self.km:
            # A recovered assignment has no live local kernel manager. Its
            # remote files are reconciled via an independent helper in release.
            return
        if not discard:
            if not link or not link.writer:
                raise FinalSyncError('Cannot sync a disconnected kernel. Reconnect or discard unsynced changes.')
            link.drained.clear()
            link.send('drain')
            try:
                await asyncio.wait_for(link.drained.wait(), 120)
            except TimeoutError:
                raise FinalSyncError('Final sync did not finish. Check the kernel and retry.') from None
            if not link.clean:
                raise FinalSyncError('Final sync failed. Resolve file conflicts or retry Sync Now.')
        # A borrowed comm must close while its kernel can still acknowledge it.
        # The worker does not own this kernel and must not DELETE it itself.
        sync = self.syncs.get(vm.id)
        if sync and not sync.helper and len(vm.kernels) == 1 and not self.terminals.get(vm.id):
            await self.close_sync(vm, discard)
        self.stopping.add(kernel)
        try:
            await self.km.shutdown_kernel(kernel)
        except (OSError, RuntimeError, KeyError) as exc:
            raise UserError('Jupyter could not stop the kernel.') from exc
        finally:
            self.stopping.remove(kernel)
        if not discard and (not link.shutdown_ok or link.restarting):
            raise UserError('Colab did not confirm kernel shutdown.')
        self.control.links.pop(kernel, None)
        self.leases.retire(kernel=kernel)

    async def release(self, vm, *, discard=False):
        if vm.id not in self.runtimes:
            return
        if discard and (not vm.endpoint or not vm.owned):
            # No verified identifier: forget only the local record, never stop a guessed VM.
            del self.runtimes[vm.id]
            self.save()
            return
        if not vm.owned:
            raise UserError('This assignment is not owned by this server.')
        if not vm.endpoint:
            raise UserError('Unknown allocation result. Check Google Colab before retrying.')
        vm.status = 'Releasing'
        self.save()
        try:
            shells = self.terminals.pop(vm.id, {})
            for ident, entry in shells.items():
                timer = self.detached.pop(ident, None)
                if timer:
                    timer.cancel()
                self.leases.retire(terminal=ident)
                await entry['shell'].close()
            sync = self.syncs.get(vm.id)
            # A live bridge drains its own writes. A terminal, native shutdown
            # or previous server can leave files without a bridge to drain them.
            if not discard and (shells or (sync or vm.generation) and self.needs_helper(vm)):
                try:
                    self.grants.validate(Path(vm.folder), vm.folder)
                    sync = self.coordinator(vm)
                    if not await sync.flush(terminal=True, force=True):
                        raise UserError('No idle file channel.')
                except UserError as exc:
                    raise FinalSyncError(f'Final sync failed: {exc}') from exc
            for kernel in list(vm.kernels):
                await self.shutdown(vm, kernel, discard)
            await self.close_sync(vm, discard)
            await self.provider.stop(vm.name, vm.endpoint)
        except UserError as exc:
            self.block(vm, exc)
            raise
        for kernel in vm.kernels:
            self.control.links.pop(kernel, None)
            self.leases.retire(kernel=kernel)
        del self.runtimes[vm.id]
        self.save()

    async def close(self):
        if self.closed:
            return
        self.closed = True
        for p in self.pending.values():
            p.future.cancel()
        for timer in self.detached.values():
            timer.cancel()
        await self.leases.stop()
        if self.recovery is not None:
            await self.recovery
        if self.finalizers:
            await asyncio.gather(*self.finalizers)
        for vm in list(self.runtimes.values()):
            async with self.locks[vm.folder]:
                if vm.owned and vm.status != 'Recovery required' and not vm.status.startswith('Release blocked'):
                    try:
                        await self.release(vm)
                    except UserError:
                        # Keep the durable recovery record for the next server.
                        pass
                if sync := self.syncs.pop(vm.id, None):
                    try:
                        await sync.close()
                    except UserError as exc:
                        self.block(vm, exc)
        await self.control.close()
        self.provider.release_account()
        if self.lock is not None:
            os.close(self.lock)
            self.lock = None
