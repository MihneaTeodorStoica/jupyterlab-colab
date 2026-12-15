"""Only launch the bridge after the owning server authorizes attachment."""

import asyncio
import sys
from jupyter_client.provisioning.local_provisioner import LocalProvisioner

from .errors import UserError


class ColabProvisioner(LocalProvisioner):
    def get_shutdown_wait_time(self, recommended):
        # The remote DELETE and its verification each have a 10-second timeout.
        return max(recommended, 50)

    async def pre_launch(self, **kwargs):
        owner = self.parent.parent
        manager = getattr(owner, 'colab_manager', None)
        if manager is None:
            raise RuntimeError('Enable jupyterlab-colab on a local Jupyter Server first.')
        await owner.colab_access.require_launch()
        launch = await super().pre_launch(**kwargs)
        launch['env'] = await manager.prepare(self.kernel_id, launch.get('cwd'), launch['env'].get('JPY_SESSION_NAME'))
        launch['cmd'] = [sys.executable, '-I', '-m', 'jupyterlab_colab.kernel', self.parent.connection_file]
        return launch

    async def launch_kernel(self, cmd, **kwargs):
        manager = self.parent.parent.colab_manager
        link = manager.control.links[self.kernel_id]
        try:
            info = await super().launch_kernel(cmd, **kwargs)
            async with asyncio.timeout(600):
                while not link.ready.done():
                    if await self.poll() is not None:
                        raise UserError('Colab could not start the bridge. Check Manage Runtimes.')
                    await asyncio.wait({link.ready}, timeout=.2)
            if error := link.ready.result():
                raise UserError(error)
            return info
        except (Exception, asyncio.CancelledError):
            if self.process is not None and await self.poll() is None:
                await self.kill()
                await self.wait()
            await manager.startup_failed(self.kernel_id)
            raise
