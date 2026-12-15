"""Simulate Colab allocation only. Kernels use real Jupyter HTTP and WebSocket APIs."""

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
from unittest.mock import patch

from colab_cli.client import COLAB_CLIENT_AGENT_HEADER
from colab_cli.commands.session import GPU_ACCELERATORS, TPU_ACCELERATORS, resolve_runtime_options
from colab_cli.state import SessionState, StateStore, private_opener
from tornado.httpclient import AsyncHTTPClient

from jupyterlab_colab import coordinator, runtime
from jupyterlab_colab.errors import UserError
from jupyterlab_colab.provider import Provider
from jupyterlab_colab.provisioner import ColabProvisioner


def content_command(command, content: Path):
    """Run the installed module in isolated mode with the simulated VM's /content."""
    python, isolate, switch, module, *args = command
    assert (python, isolate, switch) == (sys.executable, '-I', '-m')
    bootstrap = (
        'import runpy, sys; from pathlib import Path; from jupyterlab_colab import transport; '
        'transport.REMOTE_ROOT = Path(sys.argv.pop(1)); '
        'runpy.run_module(sys.argv.pop(1), run_name="__main__", alter_sys=True)'
    )
    return [python, isolate, '-c', bootstrap, str(content), module, *args]


def _stop(server):
    if server.poll() is None:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(server.pid, signal.SIGKILL)
            server.wait()


class LoopbackProvider(Provider):
    def __init__(self, private, *, managed, servers):
        super().__init__(private, managed.parent / '.config' / 'jupyterlab-colab')
        self.managed = managed
        self.servers = servers

    @property
    def store(self):
        # StateStore creates its parent directory. Do not construct it at Lab startup.
        return StateStore(str(self.home / '.config/colab-cli/sessions.json'))

    async def login(self):
        with open(self.credentials, 'w', opener=private_opener) as output:
            json.dump(dict(type='authorized_user', client_id='test-only', client_secret='test-only',
                           refresh_token='test-only'), output)

    async def logout(self):
        assert not self.servers, 'Release assignments before signing out'
        await super().logout()

    async def usage(self):
        return f'Loopback: {len(self.servers)} active assignments, no compute charges.'

    async def lookup(self, name):
        if name not in self.servers or self.servers[name].poll() is not None:
            return None
        session = self.store.get(name)
        return dict(endpoint=session.endpoint, hardware='CPU' if session.accelerator == 'NONE' else session.accelerator,
                    highRam=session.machine_shape == 'HIGH_RAM')

    async def allocate(self, name, hardware, high_ram):
        assert name not in self.servers, 'Duplicate simulated assignment'
        variant, accelerator, shape = resolve_runtime_options(
            gpu=hardware if hardware in GPU_ACCELERATORS.values() else None,
            tpu=hardware if hardware in TPU_ACCELERATORS.values() else None, high_mem=high_ram,
        )
        home = self.managed / name
        content = home / 'content'
        content.mkdir(parents=True)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        token = secrets.token_hex(24)
        url = f'http://127.0.0.1:{port}'
        server = self.servers[name] = subprocess.Popen([
            sys.executable, '-I', '-m', 'jupyter_server', '--no-browser', '--allow-root',
            '--ServerApp.ip=127.0.0.1', f'--ServerApp.port={port}', '--ServerApp.port_retries=0',
            f'--ServerApp.root_dir={content}', '--ServerApp.log_level=ERROR',
        ], cwd=content, start_new_session=True, env={
            'PATH': os.environ['PATH'], 'HOME': str(home), 'JUPYTER_NO_CONFIG': '1',
            'JUPYTER_TOKEN': token, 'JUPYTER_RUNTIME_DIR': str(home / 'run'),
        })
        try:
            async with asyncio.timeout(10):
                while server.poll() is None:
                    try:
                        await AsyncHTTPClient().fetch(url + '/api', headers={'Authorization': f'token {token}'})
                        break
                    except ConnectionRefusedError:
                        await asyncio.sleep(.05)
                else:
                    raise RuntimeError(f'Loopback server exited with status {server.returncode}')
            self.store.add(SessionState(
                name=name, url=url, token=token, token_expires_at=datetime.now(UTC) + timedelta(days=365),
                endpoint='loopback-' + secrets.token_hex(12), variant=variant.value,
                accelerator=accelerator.value, machine_shape=shape.name,
            ))
        except (Exception, asyncio.CancelledError):
            await asyncio.to_thread(_stop, self.servers.pop(name))
            raise
        return await self.lookup(name)

    def _session(self, name, endpoint):
        session = self.store.get(name)
        if not session or name not in self.servers or session.endpoint != endpoint:
            raise UserError('Unknown loopback assignment.')
        return session

    async def proxy(self, name, endpoint):
        session = self._session(name, endpoint)
        agent = COLAB_CLIENT_AGENT_HEADER
        return dict(url=session.url, token=session.token, headers={
            agent['key']: agent['value'], 'X-Colab-Runtime-Proxy-Token': session.token,
        })

    async def stop(self, name, endpoint):
        self._session(name, endpoint)
        await asyncio.to_thread(_stop, self.servers.pop(name))
        self.store.remove(name)


@contextmanager
def assignments(managed):
    servers = {}
    provider = partial(LoopbackProvider, managed=managed, servers=servers)
    prepare = ColabProvisioner.pre_launch

    async def pre_launch(self, **kwargs):
        launch = await prepare(self, **kwargs)
        content = managed / launch['env']['COLAB_SESSION'] / 'content'
        launch['cmd'] = content_command(launch['cmd'], content)
        return launch

    command = coordinator.command

    def worker(vm):
        return content_command(command(vm), managed / vm.name / 'content')

    def remote_directory(vm):
        return managed / vm.name / 'content' / ('colab-project-' + coordinator.key(vm.folder))

    with (patch.object(runtime, 'Provider', provider), patch.object(ColabProvisioner, 'pre_launch', pre_launch),
          patch.object(runtime, 'remote_directory', remote_directory), patch.object(coordinator, 'command', worker)):
        try:
            yield
        finally:
            for server in servers.values():
                _stop(server)
