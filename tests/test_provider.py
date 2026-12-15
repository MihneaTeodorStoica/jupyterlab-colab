"""Exercise the project provider against a private CLI store and simulated account."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from colab_cli.client import Accelerator, ColabRequestError, ListedAssignment, Shape
from colab_cli.common import State
from colab_cli.consumption import ConsumptionUserInfo
from colab_cli.state import SessionState, SettingsStore, StateStore

from jupyterlab_colab import _provider_worker as worker
from jupyterlab_colab.errors import UserError
from jupyterlab_colab.provider import Provider, Uncertain, options, validate


SECRET = "not-a-real-credential"


def credentials(path):
    path.write_text(json.dumps({
        "type": "authorized_user", "client_id": "test", "client_secret": SECRET, "refresh_token": SECRET,
    }))
    path.chmod(0o600)


def session(name="project", endpoint="owned"):
    return SessionState(
        name=name, endpoint=endpoint, url="https://vm.example.test/", token=SECRET,
        token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )


def assignment(endpoint="owned", accelerator=Accelerator.T4, shape=Shape.HIGH_RAM):
    return ListedAssignment(
        endpoint=endpoint, accelerator=accelerator, variant=1, machineShape=shape,
        runtimeProxyInfo={"token": "refreshed", "tokenExpiresInSeconds": 3600, "url": "https://live.example.test/"},
    )


class AccountTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.private = self.root / ".jupyterlab-colab"
        self.provider = Provider(self.private)

    async def test_no_global_credentials_or_side_effects_on_activation(self):
        global_adc = self.root / "global.json"
        credentials(global_adc)
        with patch.dict(os.environ, HOME=str(self.root), GOOGLE_APPLICATION_CREDENTIALS=str(global_adc),
                        COLAB_CLI_ASSIGN_RETRIES="3", CLOUDSDK_CONFIG="elsewhere"):
            self.assertFalse(self.provider.signed_in())
            env = self.provider.environment()
            self.assertEqual(env["COLAB_CLI_ASSIGN_RETRIES"], "0")
            self.assertNotIn("CLOUDSDK_CONFIG", env)
            for key in ("HOME", "GOOGLE_APPLICATION_CREDENTIALS", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
                self.assertTrue(Path(env[key]).is_relative_to(self.private))
            with self.assertRaisesRegex(UserError, "Sign in"):
                await self.provider.usage()
            self.assertEqual(os.environ["GOOGLE_APPLICATION_CREDENTIALS"], str(global_adc))
            self.assertFalse(self.private.exists())

    async def test_account_validation_and_project_only_logout(self):
        self.private.mkdir(mode=0o700)
        adc = self.provider.credentials
        external = self.root / "global.json"
        credentials(external)
        adc.symlink_to(external)
        self.assertFalse(self.provider.signed_in())
        adc.unlink()
        for value in ("bad json", "{}", '{"type":"service_account"}', '{"type":"authorized_user"}'):
            adc.write_text(value)
            adc.chmod(0o600)
            self.assertFalse(self.provider.signed_in())
        credentials(adc)
        self.assertTrue(self.provider.signed_in())
        adc.chmod(0o644)
        self.assertFalse(self.provider.signed_in())
        adc.chmod(0o600)
        cache = self.provider.home / ".config/colab-cli/sessions.json"
        StateStore(str(cache)).add(session())
        keep = self.private / "selection.json"
        keep.write_text("T4")
        await self.provider.logout()
        self.assertFalse(adc.exists())
        self.assertFalse(cache.exists())
        self.assertEqual(keep.read_text(), "T4")
        self.assertTrue(external.exists())

    async def test_installed_worker_uses_only_project_cache_and_validates_endpoint(self):
        self.private.mkdir(mode=0o700)
        credentials(self.provider.credentials)
        cache = self.provider.home / ".config/colab-cli/sessions.json"
        # An unexpired token exercises the real isolated subprocess without a network request.
        StateStore(str(cache)).add(session())
        access = await self.provider.proxy("project", "owned")
        self.assertEqual(access["url"], "https://vm.example.test")
        self.assertEqual(access["headers"]["X-Colab-Client-Agent"], "colab-cli")
        self.assertEqual(access["headers"]["X-Colab-Runtime-Proxy-Token"], SECRET)
        with self.assertRaisesRegex(UserError, "missing or changed"):
            await self.provider.proxy("project", "unrelated")

    def test_denial_does_not_expose_provider_error(self):
        for status, expected in ((401, "Sign in"), (403, "denied"), (429, "limit")):
            failure = ColabRequestError(SECRET, None, SimpleNamespace(status_code=status), SECRET)
            output = io.StringIO()
            with patch.object(worker, "state", SimpleNamespace()), patch.object(worker, "perform", side_effect=failure), redirect_stdout(output):
                worker.main()
            self.assertIn(expected, json.loads(output.getvalue())["error"])
            self.assertNotIn(SECRET, output.getvalue())


class RuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        private = Path(directory.name)
        self.provider = Provider(private)
        credentials(self.provider.credentials)
        self.live = []
        self.cli = State()
        self.cli._store = StateStore(str(private / "sessions.json"))
        self.cli._settings_store = SettingsStore(str(private / "settings.json"))
        self.cli._client = SimpleNamespace(list_assignments=lambda: self.live)
        self.commands = []

        async def run(module, *args, **kwargs):
            if module == "jupyterlab_colab._provider_worker":
                result = worker.perform(self.cli, *args)
                return 0, json.dumps({"value": result}).encode()
            self.assertEqual(module, "colab_cli.cli")
            self.commands.append(args)
            return self.on_command()

        self.provider._run = run

    async def test_cpu_gpu_tpu_and_fixed_memory(self):
        supported = {"CPU": None, "T4": "--gpu", "L4": "--gpu", "G4": "--gpu", "A100": "--gpu",
                     "H100": "--gpu", "V5E1": "--tpu", "V6E1": "--tpu"}
        fixed = {"L4", "V5E1", "V6E1"}
        self.assertEqual({item["name"]: item["fixed"] for item in options()}, {key: key in fixed for key in supported})
        for hardware, flag in supported.items():
            for high in (False, True):
                with self.subTest(hardware=hardware, high=high):
                    if high and hardware in fixed:
                        with self.assertRaisesRegex(UserError, "fixed"):
                            validate(hardware, high)
                        continue
                    name = f"project-{hardware}-{high}"

                    def create():
                        self.cli.store.add(session(name, name))
                        # The CLI stores the request; only the live list reports actual hardware.
                        self.live.append(assignment(name, Accelerator.NONE, Shape.STANDARD))
                        return 0, b""

                    self.on_command = create
                    result = await self.provider.allocate(name, hardware, high)
                    flags = [flag, hardware] if flag else []
                    if high:
                        flags.append("--high-mem")
                    self.assertEqual(self.commands[-1], ("--auth", "adc", "new", f"--session={name}", *flags))
                    self.assertEqual(result, {"endpoint": name, "hardware": "CPU", "highRam": False})
        for invalid in [("NONE", False), ("--gpu", False), (None, False), ([], True), ("CPU", 1), ("T4", "false")]:
            with self.assertRaises(UserError):
                validate(*invalid)

    async def test_recovers_saved_assignment_after_timeout_without_replaying(self):
        def timeout():
            self.cli.store.add(session())
            self.live.extend([assignment("unrelated"), assignment()])
            raise UserError("Timeout")

        self.on_command = timeout
        result = await self.provider.allocate("project", "T4", False)
        self.assertEqual(result, {"endpoint": "owned", "hardware": "T4", "highRam": True})
        with self.assertRaisesRegex(UserError, "already exists"):
            await self.provider.allocate("project", "T4", False)
        self.assertEqual(len(self.commands), 1)

    async def test_unknown_allocation_never_adopts_an_unmatched_vm(self):
        self.on_command = lambda: (1, b"Timeout " + SECRET.encode())
        self.live.append(assignment("unrelated"))
        with self.assertRaises(Uncertain) as caught:
            await self.provider.allocate("project", "T4", False)
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertIsNone(await self.provider.lookup("project"))
        self.assertEqual(len(self.commands), 1)

    async def test_refusals_are_actionable_and_do_not_downgrade(self):
        for diagnostic, expected in (("Allocation refused (precondition failed)", "capacity"),
                                     ("Backend rejected accelerator", "entitlement"),
                                     ("No valid default credentials", "Sign in")):
            self.on_command = lambda: (1, f"{diagnostic} {SECRET}".encode())
            with self.assertRaisesRegex(UserError, expected) as caught:
                await self.provider.allocate("project", "H100", True)
            self.assertNotIn(SECRET, str(caught.exception))
        self.assertEqual(len(self.commands), 3)

    async def test_stop_requires_ownership_and_verifies_remote_removal(self):
        self.live.extend([assignment(), assignment("other")])
        self.cli.store.add(session("second", "other"))
        with self.assertRaises(UserError):
            await self.provider.stop("project", "owned")
        self.cli.store.add(session())
        with self.assertRaises(UserError):
            await self.provider.stop("project", "other")
        self.assertFalse(self.commands)
        self.on_command = lambda: (0, b"")
        with self.assertRaisesRegex(UserError, "still lists"):
            await self.provider.stop("project", "owned")

        def release():
            self.live.pop(0)
            return 1, b"response lost"

        self.on_command = release
        await self.provider.stop("project", "owned")
        await self.provider.stop("project", "owned")
        self.assertEqual(self.commands, [("--auth", "adc", "stop", "-s", "project")] * 2)
        self.assertIsNone(self.cli.store.get("project"))
        self.assertEqual(self.cli.store.get("second").endpoint, "other")

    async def test_refresh_and_usage_are_scoped_to_account(self):
        self.cli.store.add(session().model_copy(update={"token_expires_at": None}))
        self.live.append(assignment())
        proxy = await self.provider.proxy("project", "owned")
        self.assertEqual(proxy["token"], "refreshed")
        self.assertEqual(proxy["url"], "https://live.example.test")
        self.assertEqual(self.cli.store.get("project").token, "refreshed")
        self.cli._client.get_consumption_user_info = lambda: ConsumptionUserInfo(
            paid_compute_units_balance=1.5, consumption_rate_hourly=2.3, assignments_count=4,
        )
        self.assertEqual(await self.provider.usage(), "Current balance: 1.50 compute units\nUsage rate: 2.30/hr\nActive assignments: 4")
        for url in ("http://vm.example.test/", "https://user@vm.example.test/"):
            self.cli.store.add(session().model_copy(update={"url": url}))
            with self.assertRaises(UserError):
                await self.provider.proxy("project", "owned")
