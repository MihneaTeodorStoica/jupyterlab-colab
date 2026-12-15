"""Start a disposable authenticated Lab. Never use desktop account state."""

import os
from pathlib import Path
import tempfile
from unittest.mock import patch


def main():
    smoke = Path('.smoke').resolve()
    smoke.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=smoke) as tmp:
        base = Path(tmp)
        root = base / 'project'
        root.mkdir()
        token = os.environ.pop('COLAB_TEST_TOKEN')
        for key in list(os.environ):
            if key not in {'PATH', 'LANG', 'LC_ALL', 'TZ'}:
                del os.environ[key]
        os.environ.update(HOME=tmp, JUPYTER_CONFIG_DIR=str(base / 'config'),
                          JUPYTER_DATA_DIR=str(base / 'data'), JUPYTER_RUNTIME_DIR=str(base / 'run'),
                          IPYTHONDIR=str(base / 'ipython'), NO_PROXY='localhost,127.0.0.1')
        from jupyterlab import galata
        from jupyter_server.auth.identity import IdentityProvider, User
        from jupyter_server.serverapp import ServerApp
        from traitlets.config import Config
        from tests.loopback import assignments
        from tests.tty_fixture import tty

        c = Config()
        c.ServerApp.root_dir = str(root)
        c.ServerApp.port = 18764
        c.ServerApp.ip = '127.0.0.1'
        c.ServerApp.port_retries = 0
        c.ServerApp.open_browser = False
        c.IdentityProvider.token = token
        extensions = base / 'extensions'
        extensions.mkdir()
        (extensions / 'jupyterlab-colab').symlink_to(Path('jupyterlab_colab/labextension').resolve())
        c.LabServerApp.extra_labextensions_path = [str(extensions), str(Path(galata.__file__).parent)]
        c.LabApp.expose_app_in_browser = True
        c.ServerApp.log_level = 'ERROR'
        # The token still authenticates every context. Give its owner the same
        # Jupyter username even when Playwright starts a fresh cookie jar.
        with patch.object(IdentityProvider, 'generate_anonymous_user',
                          lambda self, handler: User('galata')), assignments(base / 'managed'), tty():
            ServerApp.launch_instance(config=c)


if __name__ == '__main__':
    main()
