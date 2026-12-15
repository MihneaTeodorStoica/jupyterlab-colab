import asyncio
import json
import os
import stat
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from jupyter_server.auth.authorizer import AllowAllAuthorizer
from jupyter_server.auth.identity import PasswordIdentityProvider
from jupyter_server.serverapp import ServerApp, ServerWebApplication
from jupyter_server.services.contents.filemanager import AsyncFileContentsManager, FileContentsManager
from tornado import web
from tornado.httpclient import HTTPClientError, HTTPRequest
from tornado.testing import AsyncHTTPTestCase, gen_test
from tornado.websocket import websocket_connect

from jupyterlab_colab.errors import UserError
from jupyterlab_colab.grants import PRIVATE_DIR, Private
from jupyterlab_colab.server import _stop_jupyter_server_extension, install


class GrantsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / 'project'
        self.cwd = self.root / 'src' / 'examples'
        self.cwd.mkdir(parents=True)
        self.grants = Private(self.root)

    def test_only_canonical_visible_ancestors_are_eligible(self):
        self.assertEqual(self.grants.folders(self.cwd), [
            str(self.cwd), str(self.cwd.parent), str(self.root),
        ])
        self.assertEqual(self.grants.validate(self.cwd, str(self.root)), self.root)
        sibling = self.root / 'sibling'
        sibling.mkdir()
        for path in (str(sibling), str(self.root.parent), '.', str(self.cwd / '..'), str(self.cwd) + '/'):
            with self.subTest(path=path), self.assertRaises(UserError):
                self.grants.validate(self.cwd, path)
        for hidden in ('.config', PRIVATE_DIR):
            path = self.cwd / hidden / 'data'
            path.mkdir(parents=True)
            with self.assertRaises(UserError):
                self.grants.folders(path)
        for path in (self.root.parent, self.cwd / '..', self.cwd / 'missing', Path('src')):
            with self.subTest(path=path), self.assertRaises(UserError):
                self.grants.folders(path)
        self.assertFalse((self.root / PRIVATE_DIR).exists())

    def test_home_and_filesystem_root_cannot_be_granted(self):
        with patch.dict(os.environ, HOME=str(self.cwd.parent)):
            self.assertEqual(self.grants.folders(self.cwd), [str(self.cwd)])
            with self.assertRaises(UserError):
                self.grants.folders(self.cwd.parent)
        with self.assertRaises(UserError):
            Private(Path('/')).folders(Path('/'))

    def test_parent_replaced_after_prompt(self):
        choice = self.grants.folders(self.cwd)[-1]
        moved = self.cwd.parent.rename(self.root / 'original')
        self.cwd.parent.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(UserError):
            self.grants.validate(self.cwd, choice)

    def test_protected_state_is_lazy_and_does_not_change_project_ignore(self):
        ignore = self.root / '.gitignore'
        ignore.write_text('local-data/\n')
        private = self.grants.ensure()
        self.assertEqual(self.grants.ensure(), private)
        self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((private / '.gitignore').stat().st_mode), 0o600)
        self.assertEqual((private / '.gitignore').read_text(), '*\n')
        self.assertEqual(ignore.read_text(), 'local-data/\n')
        private.chmod(0o755)
        with self.assertRaisesRegex(UserError, 'private Colab state'):
            self.grants.ensure()

    def test_private_symlinks_are_not_followed(self):
        private = self.root / PRIVATE_DIR
        private.symlink_to(self.cwd, target_is_directory=True)
        with self.assertRaises(UserError):
            self.grants.ensure()
        self.assertFalse((self.cwd / '.gitignore').exists())
        private.unlink()
        private.mkdir(mode=0o700)
        target = self.cwd / 'target'
        target.write_text('keep')
        (private / '.gitignore').symlink_to(target)
        with self.assertRaises(UserError):
            self.grants.ensure()
        self.assertEqual(target.read_text(), 'keep')

    def test_reject_unauthenticated_or_nonlocal_servers_before_manager_install(self):
        for ip, token in [('0.0.0.0', 'test'), ('127.0.0.1', '')]:
            with self.subTest(ip=ip):
                server = SimpleNamespace(
                    root_dir=str(self.root), ip=ip, kernel_manager=SimpleNamespace(),
                    contents_manager=FileContentsManager(root_dir=str(self.root)),
                    web_app=web.Application(base_url='/', identity_provider=PasswordIdentityProvider(token=token)),
                )
                with self.assertRaisesRegex(UserError, 'localhost'):
                    install(server)
                self.assertFalse(hasattr(server.kernel_manager, 'colab_manager'))
        self.assertFalse((self.root / PRIVATE_DIR).exists())


class AccessTest(AsyncHTTPTestCase):
    base = '/local/lab/'
    api = base + 'api/jupyterlab-colab/'
    token = {'Authorization': 'token local-test-token'}

    def get_app(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name).resolve()
        self.root = home / 'project'
        self.root.mkdir()
        self.enterContext(patch.dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home / '.config'),
                                     JUPYTER_CONFIG_DIR=str(home / 'config'),
                                     JUPYTER_DATA_DIR=str(home / 'data'), JUPYTER_RUNTIME_DIR=str(home / 'run')))
        self.server = server = ServerApp(ip='127.0.0.1', root_dir=str(self.root), cookie_secret=os.urandom(32))
        server.contents_manager = AsyncFileContentsManager(root_dir=str(self.root), allow_hidden=True)
        async def launch(*args, **kwargs):
            await server.kernel_manager.colab_access.require_launch()
            return {'id': 'authorized-session'}

        server.kernel_manager = SimpleNamespace(
            log=server.log, restart_kernel=launch, kernel_model=lambda kernel_id: {'id': kernel_id},
        )
        sessions = SimpleNamespace(session_exists=lambda path: False, create_session=launch)
        identity = PasswordIdentityProvider(token='local-test-token')
        self.authorizer = AllowAllAuthorizer(identity_provider=identity)
        server.web_app = ServerWebApplication(
            jupyter_app=server, default_services=['contents', 'sessions', 'kernels'], kernel_manager=server.kernel_manager,
            contents_manager=server.contents_manager, session_manager=sessions, kernel_spec_manager=None,
            config_manager=None, event_logger=None, extra_services=[], log=server.log, base_url=self.base,
            default_url=self.base, settings_overrides={'allow_origin': '*'}, jinja_env_options={},
            identity_provider=identity, authorizer=self.authorizer,
        )
        install(server)
        self.manager = server.kernel_manager.colab_manager
        return server.web_app

    def tearDown(self):
        self.io_loop.run_sync(lambda: _stop_jupyter_server_extension(self.server))
        super().tearDown()

    @staticmethod
    def cookies(response):
        return {'Cookie': '; '.join(v.split(';', 1)[0] for v in response.headers.get_list('Set-Cookie'))}

    def test_private_state_is_not_served_even_when_hidden_files_are_visible(self):
        private = self.manager.grants.ensure()
        secret = private / 'secret.txt'
        secret.write_text('private bytes')
        (self.root / 'alias').symlink_to(private)
        (self.root / 'direct').symlink_to(secret)
        (self.root / 'linked').hardlink_to(secret)
        account = self.manager.provider.credentials
        account.parent.mkdir(mode=0o700, parents=True)
        account.write_text('private bytes')
        (self.root / 'account').symlink_to(account.parent)
        (self.root / 'account-link').hardlink_to(account)
        (self.root / '.ordinary').write_text('visible')
        contents = self.base + 'api/contents/'
        files = self.base + 'files/'
        listing = self.fetch(contents, headers=self.token)
        self.assertEqual(listing.code, 200)
        names = {entry['name'] for entry in json.loads(listing.body)['content']}
        self.assertEqual(names, {'.ordinary'})
        self.assertEqual(self.fetch(files + '.ordinary', headers=self.token).body, b'visible')
        for prefix in (contents, files):
            for path in (PRIVATE_DIR + '/secret.txt', '%2ejupyterlab-colab/secret.txt',
                         'alias/secret.txt', 'direct', 'linked', 'account/google-credentials.json', 'account-link'):
                with self.subTest(url=prefix + path):
                    response = self.fetch(prefix + path, headers=self.token)
                    self.assertEqual(response.code, 404)
                    self.assertNotIn(b'private bytes', response.body)
        for path in (PRIVATE_DIR, PRIVATE_DIR + '/secret.txt/checkpoints'):
            self.assertEqual(self.fetch(contents + path, headers=self.token).code, 404)
        self.assertEqual(self.fetch(files + 'direct', method='HEAD', headers=self.token).code, 404)

    def test_private_state_cannot_be_copied_renamed_or_mutated_via_contents(self):
        private = self.manager.grants.ensure()
        secret = private / 'secret.txt'
        secret.write_text('private bytes')
        (self.root / 'visible.txt').write_text('visible')
        folder = self.root / 'folder'
        folder.mkdir()
        (folder / 'nested').symlink_to(private)
        contents = self.base + 'api/contents/'
        path = PRIVATE_DIR + '/secret.txt'
        headers = self.token | {'Content-Type': 'application/json'}
        for method, target, body in [
            ('POST', '', {'copy_from': path}),
            ('POST', '', {'copy_from': 'folder'}),
            ('PATCH', 'visible.txt', {'path': PRIVATE_DIR + '/moved.txt'}),
            ('PUT', path, {'type': 'file', 'format': 'text', 'content': 'replace'}),
            ('DELETE', path, None),
        ]:
            with self.subTest(method=method, target=target, body=body):
                response = self.fetch(contents + target, method=method, headers=headers,
                                      body=json.dumps(body) if body is not None else None)
                self.assertEqual(response.code, 404)
        self.assertEqual(secret.read_text(), 'private bytes')
        self.assertEqual((self.root / 'visible.txt').read_text(), 'visible')
        self.assertFalse((self.root / 'folder-Copy1').exists())

    def test_authentication_execute_permission_owner_and_base_url(self):
        state = self.api + 'state'
        self.assertEqual(self.fetch(state).code, 403)
        self.assertEqual(self.fetch('/api/jupyterlab-colab/state', headers=self.token).code, 404)
        deny = lambda handler, user, action, resource: (action, resource) != ('execute', 'kernels')
        with patch.object(self.authorizer, 'is_authorized', side_effect=deny):
            self.assertEqual(self.fetch(state, headers=self.token).code, 403)
        first = self.fetch(state, headers=self.token)
        self.assertEqual(first.code, 200)
        self.assertFalse(json.loads(first.body)['signedIn'])
        owner = self.cookies(first)
        self.assertEqual(self.fetch(state, headers=owner).code, 200)
        self.assertEqual(self.fetch(state, headers=self.token).code, 403)
        self.assertEqual(self.fetch(state, headers=owner | {'Origin': 'http://example.invalid'}).code, 403)
        self.assertFalse((self.root / PRIVATE_DIR).exists())

    def test_native_session_and_restart_require_the_same_authorized_owner(self):
        with self.assertRaises(UserError):
            self.io_loop.run_sync(self.server.kernel_manager.colab_access.require_launch)
        owner = self.cookies(self.fetch(self.api + 'state', headers=self.token))
        headers = self.token | owner | {'Content-Type': 'application/json'}
        url = self.base + 'api/sessions'
        body = json.dumps({'type': 'notebook', 'path': 'test.ipynb', 'kernel': {'name': 'google-colab'}})
        self.assertEqual(self.fetch(url, method='POST', headers=headers, body=body).code, 201)
        restart = self.base + f'api/kernels/{uuid.uuid4()}/restart'
        self.assertEqual(self.fetch(restart, method='POST', headers=headers, body='').code, 200)
        # Native session creation wraps failures from a provisioner in HTTP 500.
        other = self.fetch(url, method='POST', headers=self.token, body=body)
        self.assertEqual(other.code, 500)
        self.assertIn('project owner', json.loads(other.body)['message'])
        deny = lambda handler, user, action, resource: (action, resource) != ('execute', 'kernels')
        with patch.object(self.authorizer, 'is_authorized', side_effect=deny):
            denied = self.fetch(url, method='POST', headers=headers, body=body)
            self.assertEqual(denied.code, 500)
            self.assertIn('not authorized', json.loads(denied.body)['message'])
        self.assertFalse((self.root / PRIVATE_DIR).exists())

    def test_mutations_require_xsrf_and_a_json_object(self):
        owner = self.cookies(self.fetch(self.api + 'state', headers=self.token))
        headers = owner | {'Content-Type': 'application/json'}
        route = self.api + 'requests/stale/resolve'
        self.assertEqual(self.fetch(route, headers=headers, method='POST', body='{}').code, 403)
        xsrf = uuid.uuid4().hex
        headers['Cookie'] += '; _xsrf=' + xsrf
        headers['X-XSRFToken'] = xsrf
        for body in ('[1]', 'null', 'true', 'invalid', ''):
            with self.subTest(body=body):
                self.assertEqual(self.fetch(route, headers=headers, method='POST', body=body).code, 400)
        text = headers | {'Content-Type': 'text/plain'}
        self.assertEqual(self.fetch(route, headers=text, method='POST', body='{}').code, 415)
        response = self.fetch(route, headers=headers, method='POST', body='{}')
        self.assertEqual(response.code, 400)
        self.assertIn('expired', json.loads(response.body)['error'])
        self.assertEqual(self.fetch(route, headers=headers).code, 405)
        self.assertEqual(self.fetch(self.api + 'state', headers=headers, method='POST', body='{}').code, 405)
        self.assertEqual(self.fetch(self.api + 'runtimes/x/arbitrary', headers=headers, method='POST', body='{}').code, 404)
        self.assertFalse((self.root / PRIVATE_DIR).exists())

    @gen_test
    async def test_event_origin_authentication_reconnect_and_cancellation(self):
        response = await self.http_client.fetch(self.get_url(self.api + 'state'), headers=self.token)
        owner = self.cookies(response)
        origin = self.get_url('').rstrip('/')
        browser = str(uuid.uuid4())
        events = self.get_url(self.api + 'events?browser=' + browser).replace('http:', 'ws:', 1)
        headers = owner | {'Origin': origin}
        for bad in (owner, {'Origin': origin}, self.token | {'Origin': origin},
                    headers | {'Origin': 'https://example.invalid'},
                    headers | {'Origin': origin.replace('http:', 'https:')}):
            with self.subTest(keys=bad.keys()), self.assertRaises(HTTPClientError) as error:
                await websocket_connect(HTTPRequest(events, headers=bad))
            self.assertEqual(error.exception.code, 403)
        with patch.object(self.authorizer, 'is_authorized', return_value=False):
            with self.assertRaises(HTTPClientError) as error:
                await websocket_connect(HTTPRequest(events, headers=headers))
            self.assertEqual(error.exception.code, 403)
        with self.assertRaises(HTTPClientError) as error:
            await websocket_connect(HTTPRequest(events + 'invalid', headers=headers))
        self.assertEqual(error.exception.code, 400)
        ws = await websocket_connect(HTTPRequest(events, headers=headers))
        self.assertEqual(json.loads(await ws.read_message())['requests'], [])
        pending = asyncio.create_task(self.manager.consent('kernel', self.root, 'document.ipynb'))
        try:
            request, = json.loads(await ws.read_message())['requests']
            previous = ws
            ws = await websocket_connect(HTTPRequest(events, headers=headers))
            try:
                self.assertIsNone(await previous.read_message())
            finally:
                previous.close()
            self.assertEqual(json.loads(await ws.read_message())['requests'], [request])
            url = self.get_url(self.api + 'requests/' + request['id'] + '/resolve')
            for action in ('claim', 'cancel'):
                await self.http_client.fetch(url, method='POST',
                    headers=headers | self.token | {'Content-Type': 'application/json'},
                    body=json.dumps({'action': action, 'browser': browser}))
            with self.assertRaisesRegex(UserError, 'cancelled'):
                await pending
            self.assertEqual(json.loads(await ws.read_message())['requests'], [])
            await ws.write_message('untrusted command')
            self.assertIsNone(await ws.read_message())
            self.assertEqual(ws.close_code, 1008)
            self.assertFalse((self.root / PRIVATE_DIR).exists())
        finally:
            pending.cancel()
            ws.close()
