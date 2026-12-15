"""One desktop sign-in, with a separate CLI session store per project."""

import asyncio
import fcntl
import json
import os
import shutil
import stat
import sys
from contextlib import contextmanager, suppress
from pathlib import Path

from colab_cli.client import HIGH_MEM_ONLY_ACCELERATORS, Shape, Variant
from colab_cli.commands.session import GPU_ACCELERATORS, TPU_ACCELERATORS, resolve_runtime_options

from .errors import UserError
from .grants import account_directory, account_storage


_CLI = "colab_cli.cli"
_WORKER = "jupyterlab_colab._provider_worker"
_LOGIN = "jupyterlab_colab.login"
_MAX_REPLY = 64 * 1024
_AUTH = "Sign in to Google Colab, then retry."
_UNCERTAIN = (
    "Colab did not confirm the allocation. A runtime may still be using compute units. "
    "Check your active sessions in Google Colab before connecting again."
)


class Uncertain(UserError):
    """The provider may have created a billable runtime. Do not retry automatically."""


def options() -> list[dict]:
    return [{"name": "CPU", "fixed": False}] + [
        {"name": value.value, "fixed": value in HIGH_MEM_ONLY_ACCELERATORS}
        for group in (GPU_ACCELERATORS, TPU_ACCELERATORS) for value in group.values()
    ]


def _flags(hardware: str, high_ram: bool) -> list[str]:
    if not isinstance(hardware, str) or not isinstance(high_ram, bool):
        raise UserError("Select a runtime type and a valid High RAM setting.")
    gpu = hardware if hardware in GPU_ACCELERATORS.values() else None
    tpu = hardware if hardware in TPU_ACCELERATORS.values() else None
    if hardware != "CPU" and not (gpu or tpu):
        raise UserError("Select a supported Colab runtime type.")
    variant, accelerator, shape = resolve_runtime_options(gpu=gpu, tpu=tpu, high_mem=high_ram)
    if high_ram and accelerator in HIGH_MEM_ONLY_ACCELERATORS:
        raise UserError("This runtime has a fixed memory size. Turn off High RAM.")
    flags = []
    if variant != Variant.DEFAULT:
        flags.extend(["--gpu" if variant == Variant.GPU else "--tpu", accelerator.value])
    if shape == Shape.HIGH_RAM:
        flags.append("--high-mem")
    return flags


def validate(hardware: str, high_ram: bool) -> None:
    _flags(hardware, high_ram)


def _refusal(diagnostic: bytes) -> str | None:
    # The CLI translates some errors into Typer exits. Match only known refusals;
    # a traceback, timeout or transport error is not proof allocation failed.
    if b"Allocation refused (precondition failed)" in diagnostic:
        return "Colab reached a session, usage or capacity limit. Release a runtime or try again later."
    if b"Backend rejected accelerator" in diagnostic or b"Forbidden" in diagnostic:
        return "Colab denied this runtime. Check your account's quota and hardware entitlement."
    if b"No valid default credentials" in diagnostic or b"Unauthorized" in diagnostic:
        return _AUTH
    return None


class Provider:
    def __init__(self, private: Path, account_dir: Path | None = None):
        self.private = private
        self.home = private / "cli"
        self.credentials = (account_dir or account_directory()) / "google-credentials.json"
        self._account_fd = None

    def _lock_account(self, mode):
        try:
            with account_storage(self.credentials.parent, create=True) as directory:
                fd = os.open(".", os.O_DIRECTORY, dir_fd=directory)
        except (OSError, ValueError):
            raise UserError(
                f"Cannot protect the Colab sign-in. Check {self.credentials.parent}. "
                "It must be a private directory you own (0700), not a link."
            ) from None
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise UserError(
                "Another project is using this Colab account. Finish signing in or release "
                "active runtimes in all projects before changing accounts."
            ) from None
        return fd

    @contextmanager
    def changing_account(self):
        fd = self._lock_account(fcntl.LOCK_EX)
        try:
            yield
        finally:
            os.close(fd)

    def hold_account(self):
        if self._account_fd is None:
            fd = self._lock_account(fcntl.LOCK_SH)
            if not self.signed_in():
                os.close(fd)
                raise UserError(_AUTH)
            self._account_fd = fd

    def release_account(self):
        if self._account_fd is not None:
            os.close(self._account_fd)
            self._account_fd = None

    def environment(self) -> dict[str, str]:
        # Do not inherit credentials, CLI options or Python paths from the server.
        env = {key: value for key, value in os.environ.items() if key.lower() in {
            "path", "lang", "lc_all", "lc_ctype", "tz", "http_proxy", "https_proxy",
            "no_proxy", "requests_ca_bundle", "ssl_cert_file", "ssl_cert_dir",
        }}
        env.update(
            HOME=str(self.home),
            XDG_CONFIG_HOME=str(self.home / ".config"),
            XDG_DATA_HOME=str(self.home / ".local/share"),
            XDG_STATE_HOME=str(self.home / ".local/state"),
            XDG_CACHE_HOME=str(self.home / ".cache"),
            XDG_RUNTIME_DIR=str(self.home / "run"),
            GOOGLE_APPLICATION_CREDENTIALS=str(self.credentials),
            PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring",
            COLAB_CLI_ASSIGN_RETRIES="0",
            COLAB_CLI_REQUEST_TIMEOUT="90",
            NO_COLOR="1",
            COLUMNS="240",
        )
        return env

    def signed_in(self) -> bool:
        # This is also called on activation, before the state directory is created.
        try:
            with account_storage(self.credentials.parent) as directory:
                fd = os.open(self.credentials.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, 'rb') as src:
                    info = os.fstat(fd)
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                            or info.st_mode & 0o077 or info.st_size > _MAX_REPLY):
                        return False
                    data = json.load(src)
        except (OSError, ValueError):
            return False
        return isinstance(data, dict) and data.get("type") == "authorized_user" and all(
            isinstance(data.get(key), str) and data[key] for key in ("client_id", "client_secret", "refresh_token")
        )

    async def _run(self, module: str, *args: str, timeout: int = 105) -> tuple[int, bytes]:
        # Keep the desktop's actual HOME and browser profile only for the loopback login.
        pipe, discard = asyncio.subprocess.PIPE, asyncio.subprocess.DEVNULL
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-m", module, *args,
                cwd=self.private, env=None if module == _LOGIN else self.environment(), umask=0o077,
                stdin=discard, stdout=pipe if module == _WORKER else discard,
                stderr=pipe if module == _CLI else discard,
            )
        except OSError:
            raise UserError("Cannot start the Colab helper. Check the installation and project permissions.") from None
        try:
            async with asyncio.timeout(timeout):
                stream = process.stdout or process.stderr
                output = b""
                if stream is not None:
                    try:
                        await stream.readexactly(_MAX_REPLY + 1)
                    except asyncio.IncompleteReadError as exc:
                        output = exc.partial
                    else:
                        raise UserError("Colab returned an unexpected response. Check your runtime status.")
                return await process.wait(), output
        except TimeoutError:
            raise UserError("Colab did not respond in time. Check your connection and runtime status.") from None
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.communicate()

    async def _request(self, action: str, *args: str):
        if not self.signed_in():
            raise UserError(_AUTH)
        status, response = await self._run(_WORKER, action, *args)
        if status:
            raise UserError("Cannot reach Colab. Check your connection and Google sign-in, then retry.")
        try:
            reply = json.loads(response)
        except ValueError:
            raise UserError("The Colab helper returned an invalid response. Check the installation.") from None
        if "error" in reply:
            raise UserError(reply["error"])
        return reply["value"]

    async def login(self) -> None:
        status, _ = await self._run(_LOGIN, str(self.credentials), timeout=320)
        if status or not self.signed_in():
            raise UserError("Google sign-in did not complete. Check your desktop browser and select Sign In to retry.")

    async def logout(self) -> None:
        # The runtime manager drains owned assignments first. Never invoke CLI logout:
        # it also removes the OS keyring entry shared by other applications.
        try:
            cache = self.home / ".config" / "colab-cli"
            if cache.exists():
                await asyncio.to_thread(shutil.rmtree, cache)
            self.credentials.unlink(missing_ok=True)
        except OSError:
            raise UserError("Could not remove your Colab sign-in. Check the account and project permissions.") from None

    async def usage(self) -> str:
        return await self._request("usage")

    async def lookup(self, name: str) -> dict | None:
        return await self._request("lookup", name)

    async def allocate(self, name: str, hardware: str, high_ram: bool) -> dict:
        flags = _flags(hardware, high_ram)
        if await self._request("prepare", name) is not None:
            raise UserError("This Colab session already exists. Reconnect from Manage Runtimes.")
        try:
            status, diagnostic = await self._run(_CLI, "--auth", "adc", "new", f"--session={name}", *flags, timeout=200)
        except UserError:
            # Even a killed CLI may already have saved the newly created session.
            pass
        else:
            if status and (message := _refusal(diagnostic)):
                raise UserError(message)
        try:
            runtime = await self.lookup(name)
        except UserError:
            raise Uncertain(_UNCERTAIN) from None
        if runtime is None:
            # The remote list has no CLI names. Never claim an unmatched VM.
            raise Uncertain(_UNCERTAIN)
        return runtime

    async def stop(self, name: str, endpoint: str) -> None:
        if await self._request("release", name, endpoint) is None:
            return
        # A failed command can still have released the VM. Verify against the live
        # list, not the command's exit code or removal from the local CLI store.
        with suppress(UserError):
            await self._run(_CLI, "--auth", "adc", "stop", "-s", name, timeout=200)
        if await self._request("verify", name, endpoint) is not None:
            raise UserError("Colab still lists this runtime. It may be using compute units. Retry Release Runtime.")

    async def proxy(self, name: str, endpoint: str) -> dict:
        return await self._request("proxy", name, endpoint)
