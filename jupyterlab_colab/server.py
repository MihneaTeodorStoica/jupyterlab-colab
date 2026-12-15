"""Authenticated Jupyter Server endpoints for one local Colab owner."""

import asyncio
import errno
import ipaddress
import json
import os
import re
import stat
import uuid
from functools import wraps
from pathlib import Path

from jupyter_core.utils import ensure_async
from jupyter_server.auth.decorator import authorized, ws_authenticated
from jupyter_server.auth.identity import IdentityProvider, PasswordIdentityProvider
from jupyter_server.base.call_context import CallContext
from jupyter_server.base.handlers import APIHandler, AuthenticatedFileHandler, JupyterHandler
from jupyter_server.base.websocket import WebSocketMixin
from jupyter_server.extension.application import ExtensionApp
from jupyter_server.services.contents.filecheckpoints import FileCheckpoints
from jupyter_server.services.contents.filemanager import AsyncFileContentsManager, FileContentsManager
from jupyter_server.utils import url_path_join
from tornado import web
from tornado.websocket import WebSocketClosedError, WebSocketHandler

from .errors import UserError
from .grants import PRIVATE_DIR, account_directory

_ID = r'[a-zA-Z0-9_-]{1,128}'
_ROUTES = (
    rf'(state|login|logout|usage|editors|terminals|requests/{_ID}/resolve|'
    rf'runtimes/{_ID}/(?:change|interrupt|release|discard|resolve|sync|cancel)|views/{_ID}/(?:attach|close))'
)


class _PrivatePath(web.HTTPError, PermissionError):
    """Jupyter skips EACCES in a listing; explicit requests must return 404."""

    def __init__(self):
        super().__init__(404)
        self.errno = errno.EACCES


def _public(path, private):
    """Deny both the reserved name and aliases, even with allow_hidden enabled."""
    path = Path(path)
    resolved = path.resolve()
    account = account_directory()
    if (PRIVATE_DIR in path.parts or PRIVATE_DIR in resolved.parts
            or path.is_relative_to(account) or resolved.is_relative_to(account)):
        raise _PrivatePath()
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return  # New Contents destinations need not exist yet.
    if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        for directory in (private, account):
            for entry in directory.rglob('*'):
                if os.path.samestat(info, entry.lstat()):
                    raise _PrivatePath()


def _check_copy(source, private):
    # FileContentsManager uses shutil.copytree, which follows nested links without
    # consulting the manager's path resolver for each file.
    if not os.path.isdir(source):
        return
    seen = set()
    for directory, subdirs, files in os.walk(source, followlinks=True):
        _public(directory, private)
        resolved = os.path.realpath(directory)
        if resolved in seen:
            subdirs.clear()
            continue
        seen.add(resolved)
        for name in files:
            _public(os.path.join(directory, name), private)


class _Files(AuthenticatedFileHandler):
    def validate_absolute_path(self, root, absolute_path):
        _public(absolute_path, Path(root) / PRIVATE_DIR)
        return super().validate_absolute_path(root, absolute_path)


def _protect_contents(serverapp, base):
    cm = serverapp.contents_manager
    if not isinstance(cm, (FileContentsManager, AsyncFileContentsManager)):
        raise UserError('Colab requires a local file contents manager.')
    root = Path(serverapp.root_dir).resolve(strict=True)
    if (Path(cm.root_dir).resolve(strict=True) != root
            or cm.files_handler_class is not AuthenticatedFileHandler
            or not isinstance(cm.checkpoints, FileCheckpoints)):
        raise UserError('Cannot protect private Colab state with these Jupyter file handlers.')
    private = root / PRIVATE_DIR

    def guard(resolve):
        @wraps(resolve)
        def checked(*args, **kwargs):
            path = resolve(*args, **kwargs)
            _public(path, private)
            return path
        return checked

    # Guard the instance, not the global class. This also covers body-supplied
    # copy/rename targets and the independent checkpoint and raw file paths.
    cm.hide_globs = [*cm.hide_globs, PRIVATE_DIR]
    cm._get_os_path = guard(cm._get_os_path)
    cm.checkpoints._get_os_path = guard(cm.checkpoints._get_os_path)
    cm.checkpoints.checkpoint_path = guard(cm.checkpoints.checkpoint_path)
    copy = cm.copy
    if isinstance(cm, AsyncFileContentsManager):
        async def checked_copy(from_path, to_path=None):
            await asyncio.to_thread(_check_copy, cm._get_os_path(from_path), private)
            return await copy(from_path, to_path)
    else:
        def checked_copy(from_path, to_path=None):
            _check_copy(cm._get_os_path(from_path), private)
            return copy(from_path, to_path)
    cm.copy = checked_copy
    serverapp.web_app.add_handlers('.*$', [
        (url_path_join(base, 'files/(.*)'), _Files, cm.files_handler_params),
    ])


def _local(host):
    if host == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _Access:
    def __init__(self, manager):
        self.manager = manager
        self.owner = None
        self.events = {}
        manager.notify = self.broadcast

    def require_owner(self, handler, *, socket=False):
        request = handler.request
        origin = request.headers.get('Origin')
        if not _local(request.remote_ip) or not _local(request.host_name):
            raise web.HTTPError(403)
        if socket or origin is not None:
            if not origin or origin.lower() != f'{request.protocol}://{request.host}'.lower():
                raise web.HTTPError(403)
        # Jupyter's token login also issues a signed, browser-specific user ID.
        # Do not let a second login adopt an already open project's credentials.
        username = handler.current_user.username
        if not username or self.owner not in (None, username):
            raise web.HTTPError(403)
        self.owner = username

    async def require_launch(self):
        """Check native session creation and restart, not only our own HTTP endpoints."""
        handler = CallContext.get(CallContext.JUPYTER_HANDLER)
        if (handler is None or getattr(handler.kernel_manager, 'colab_access', None) is not self
                or not handler.current_user or handler.request.method not in ('POST', 'PATCH')):
            raise UserError('Start or restart Colab from this server’s signed-in JupyterLab session.')
        allowed = await ensure_async(
            handler.authorizer.is_authorized(handler, handler.current_user, 'execute', 'kernels')
        )
        if not allowed:
            raise UserError('You are not authorized to execute Colab kernels.')
        try:
            self.require_owner(handler)
        except web.HTTPError:
            raise UserError('Only the signed-in Colab project owner can start this kernel.') from None

    def broadcast(self):
        if not self.events:
            return
        payload = json.dumps(self.manager.state())
        for peer in tuple(self.events.values()):
            try:
                peer.write_message(payload)
            except WebSocketClosedError:
                peer.close()


class _API(APIHandler):
    def initialize(self, access):
        self.access = access
        self.set_header('Cache-Control', 'no-store')

    @web.authenticated
    @authorized(action='execute', resource='kernels')
    def get(self, route):
        if route != 'state':
            raise web.HTTPError(405)
        self.access.require_owner(self)
        self.finish(self.access.manager.state())

    @web.authenticated
    @authorized(action='execute', resource='kernels')
    async def post(self, route):
        if route == 'state':
            raise web.HTTPError(405)
        if not self.token_authenticated and self.settings.get('disable_check_xsrf'):
            web.RequestHandler.check_xsrf_cookie(self)
        self.access.require_owner(self)
        if self.request.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
            raise web.HTTPError(415)
        if len(self.request.body) > 65536:
            raise web.HTTPError(413)
        try:
            body = json.loads(self.request.body.decode('utf-8'))
        except (ValueError, RecursionError):
            raise web.HTTPError(400) from None
        if not isinstance(body, dict):
            raise web.HTTPError(400)
        try:
            result = await self.access.manager.action(route, body)
        except UserError as exc:
            self.set_status(400)
            result = {'error': str(exc)}
        self.finish(result)


class ColabSocket(WebSocketMixin, WebSocketHandler, JupyterHandler):
    """Require the same local owner, origin and execute permission before upgrade."""

    def initialize(self, access):
        self.access = access
        self.manager = access.manager

    @ws_authenticated
    @authorized(action='execute', resource='kernels')
    async def get(self, *args, **kwargs):
        self.access.require_owner(self, socket=True)
        await super().get(*args, **kwargs)


class _Events(ColabSocket):
    browser = ''

    async def prepare(self):
        await super().prepare()
        ids = self.get_query_arguments('browser')
        try:
            if len(ids) != 1 or str(uuid.UUID(ids[0])) != ids[0]:
                raise ValueError
        except ValueError:
            raise web.HTTPError(400) from None
        self.browser = ids[0]

    def open(self):
        super().open()
        previous = self.access.events.get(self.browser)
        self.access.events[self.browser] = self
        if previous is not None:
            previous.close()
        self.manager.connected(self.browser)
        self.write_message(self.manager.state())

    def on_message(self, message):
        self.close(1008, 'This event channel is read-only.')

    def on_close(self):
        if self.access.events.get(self.browser) is self:
            del self.access.events[self.browser]
            self.manager.disconnected(self.browser)


def install(serverapp):
    from .runtime import RuntimeManager
    from .terminal import TerminalSocket

    app = serverapp.web_app
    base = re.escape(app.settings['base_url'])
    _protect_contents(serverapp, base)
    identity = app.settings['identity_provider']
    if (not _local(serverapp.ip) or not identity.auth_enabled
            or type(identity) not in (IdentityProvider, PasswordIdentityProvider)):
        raise UserError('Colab requires an authenticated, single-user Jupyter server on localhost.')
    access = _Access(RuntimeManager(serverapp))
    serverapp.kernel_manager.colab_access = access
    serverapp.kernel_manager.colab_manager = access.manager
    prefix = url_path_join(base, 'api/jupyterlab-colab')
    app.add_handlers('.*$', [
        (url_path_join(prefix, _ROUTES), _API, {'access': access}),
        (url_path_join(prefix, 'events'), _Events, {'access': access}),
        (url_path_join(prefix, rf'terminals/({_ID})/ws'), TerminalSocket, {'access': access}),
    ])


async def _stop_jupyter_server_extension(serverapp):
    manager = getattr(serverapp.kernel_manager, 'colab_manager', None)
    if manager is not None:
        await manager.close()


class ColabExtensionApp(ExtensionApp):
    name = 'jupyterlab_colab'

    def initialize_handlers(self):
        install(self.serverapp)

    async def stop_extension(self):
        await _stop_jupyter_server_extension(self.serverapp)
