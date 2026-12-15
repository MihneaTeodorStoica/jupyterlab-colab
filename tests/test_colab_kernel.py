"""Exercise the local bridge and pinned CLI client against real IPython.

A direct peer supplies approved launches and a loopback Jupyter Server stands
in for Colab's managed Jupyter endpoint. The signed local channels are real.
"""

import json
import logging
import multiprocessing
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from jupyter_client import BlockingKernelClient, write_connection_file
from jupyter_client.session import Session

from jupyterlab_colab.remote_fs import CHUNK


class DirectPeer:
    def __init__(self, fixture, ids, pipe):
        folder = fixture / "project" / "work"
        self.config = {
            "name": "jupyter-colab", "endpoint": "local-fixture", "ids": ids,
            "key": "fixture", "cwd": "nested", "folder": str(folder),
            "private": str(folder.parent / ".jupyterlab-colab"),
        }
        self.pipe = pipe
        self.worker = None

    def request(self, op, **fields):
        if op == "config":
            return self.config
        if op == 'attached':
            self.config['ids'] = fields
        if op == 'sync':
            from jupyterlab_colab.sync_worker import Sync
            if self.worker is None:
                self.worker = Sync(self.config, lambda event: None)
            ids = [self.config['ids']['kernel_id']]
            return self.worker.sync(users=ids, idle=ids)
        if op == 'shutdown' and self.worker:
            self.worker.close()
            self.worker = None
        self.pipe.send((op, fields))
        return {}

    def poll(self):
        return [self.pipe.recv()] if self.pipe.poll() else []

    def close(self):
        self.pipe.close()


def launch_bridge(fixture, connection, peer):
    os.environ["HOME"] = str(fixture / "cli")
    import colab_cli.common
    from jupyter_kernel_client.wsclient import WSChannel

    from jupyterlab_colab import kernel, transport

    logging.disable(logging.CRITICAL)

    def get_session(name, *, ignore_missing_session):
        if name == "jupyter-colab":
            return SimpleNamespace(**json.loads((fixture / "assignment.json").read_text()))

    colab_cli.common.state = SimpleNamespace(get_session=get_session)
    transport.REMOTE_ROOT = fixture / "remote"

    # The loopback Jupyter Server is more permissive than the Colab proxy.
    send = WSChannel.send

    def require_socket_session(channel, message):
        if message["header"]["session"] != channel.session.session:
            raise ConnectionError("Colab proxy rejects foreign request sessions")
        send(channel, message)

    WSChannel.send = require_socket_session
    os.chdir(Path(peer.config["folder"]) / peer.config["cwd"])
    kernel.run(connection, peer=peer)


class KernelIntegrationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.workspace = self.base / "project" / "work"
        (self.workspace / "nested").mkdir(parents=True)
        self.peers = {}
        self.ids = {}
        remote = self.base / "remote"
        remote.mkdir()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        self.token = "loopback-test-only"
        log = (self.base / "server.log").open("w+")
        self.addCleanup(log.close)
        server = subprocess.Popen([
            sys.executable, "-m", "jupyter_server", "--no-browser", "--allow-root",
            "--ServerApp.ip=127.0.0.1", f"--ServerApp.port={port}", "--ServerApp.port_retries=0",
            f"--ServerApp.root_dir={remote}", f"--IdentityProvider.token={self.token}",
        ], cwd=remote, env=os.environ | {
            "HOME": str(self.base), "JUPYTER_CONFIG_DIR": str(self.base / "config"),
            "JUPYTER_DATA_DIR": str(self.base / "data"), "JUPYTER_RUNTIME_DIR": str(self.base / "run"),
            "IPYTHONDIR": str(self.base / "ipython"),
        }, stdout=log, stderr=log, start_new_session=True)
        self.addCleanup(self.stop_server, server)
        request = urllib.request.Request(self.url + "/api", headers={"Authorization": f"token {self.token}"})
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and server.poll() is None:
            try:
                with urllib.request.urlopen(request, timeout=1) as response:
                    if response.status == 200:
                        break
            except (OSError, urllib.error.URLError):
                time.sleep(0.05)
        else:
            log.seek(0)
            self.fail(f"Test server did not start:\n{log.read()}")
        self.assignment = self.base / "assignment.json"
        self.assignment.write_text(json.dumps({
            "url": self.url, "endpoint": "local-fixture", "token": self.token,
            "kernel_id": None, "session_id": None,
        }))

    @staticmethod
    def stop_server(server):
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(server.pid, signal.SIGKILL)
                server.wait()

    @staticmethod
    def stop_bridge(process):
        if process.is_alive():
            process.terminate()
            process.join(3)
        if process.is_alive():
            process.kill()
            process.join()

    def event(self, expected, slot="first"):
        pipe = self.peers[slot]
        while pipe.poll(12):
            op, fields = pipe.recv()
            if op == expected:
                return fields
            self.assertIn(op, ("busy", "idle"))
        self.fail(f"Bridge did not report {expected}")

    def connect(self, slot="first"):
        connection = self.base / f"kernel-{time.monotonic_ns()}.json"
        write_connection_file(str(connection), ip="127.0.0.1", key=b"fixture-hmac-key")
        context = multiprocessing.get_context("spawn")
        self.peers[slot], pipe = context.Pipe()
        self.addCleanup(self.peers[slot].close)
        peer = DirectPeer(self.base, self.ids.get(slot, {}), pipe)
        process = context.Process(target=launch_bridge, args=(self.base, connection, peer))
        process.start()
        pipe.close()
        self.addCleanup(self.stop_bridge, process)
        self.ids[slot] = self.event("attached", slot)
        client = BlockingKernelClient(connection_file=str(connection))
        client.load_connection_file()
        client.start_channels()
        self.addCleanup(client.stop_channels)
        client.wait_for_ready(timeout=15)
        return process, client

    def reply(self, get_msg, parent, timeout=12, *, session=None):
        deadline = time.monotonic() + timeout
        while True:
            message = get_msg(timeout=max(deadline - time.monotonic(), 0))
            if message["parent_header"].get("msg_id") == parent:
                if session is not None:
                    self.assertEqual(message["parent_header"]["session"], session)
                return message["content"]

    def outputs(self, client, parent):
        messages = []
        while True:
            message = client.get_iopub_msg(timeout=12)
            if message["parent_header"].get("msg_id") != parent:
                continue
            self.assertEqual(message["parent_header"]["session"], client.session.session)
            messages.append((message["msg_type"], message["content"]))
            if message["msg_type"] == "status" and message["content"]["execution_state"] == "idle":
                return messages

    def execute(self, client, code):
        parent = client.execute(code)
        reply = self.reply(client.get_shell_msg, parent, session=client.session.session)
        return reply, self.outputs(client, parent)

    def shutdown(self, process, client, restart, slot="first"):
        parent = client.shutdown(restart=restart)
        reply = self.reply(client.get_control_msg, parent)
        self.assertEqual(reply, {"status": "ok", "restart": restart})
        self.assertEqual(self.event("shutdown", slot), {"ok": True, "restart": restart})
        if not restart:
            del self.ids[slot]
        process.join(10)
        self.assertEqual(process.exitcode, 0)
        client.stop_channels()

    def test_persistent_kernel_and_mirrored_files_across_restart(self):
        local_input = self.workspace / "source.txt"
        local_input.write_text("first")
        (self.workspace / "nested" / "private.ipynb").write_text("not a remote file")
        (self.workspace / "nested" / ".secret").write_text("not a remote file either")
        process, client = self.connect()
        reply, output = self.execute(client, f"""
from pathlib import Path
from IPython.display import display
import sys
assert Path.cwd().name == 'nested'
assert not Path('private.ipynb').exists() and not Path('.secret').exists()
saved_value = Path('../source.txt').read_text()
print(saved_value, flush=True)
print('stderr', file=sys.stderr, flush=True)
Path('checkpoint.bin').write_bytes(b'z' * {CHUNK + 17})
display({{'text/html': '<b>rich output</b>'}}, raw=True)
""")
        self.assertEqual(reply.get("status"), "ok", reply)
        self.assertEqual(reply["execution_count"], 1)
        self.assertEqual((self.workspace / "nested" / "checkpoint.bin").read_bytes(), b"z" * (CHUNK + 17))
        self.assertIn(("stream", {"name": "stdout", "text": "first\n"}), output)
        self.assertIn(("stream", {"name": "stderr", "text": "stderr\n"}), output)
        self.assertTrue(any(kind == "display_data" and data["data"]["text/html"] == "<b>rich output</b>" for kind, data in output))
        parent = client.complete("saved_val", 9)
        self.assertIn("saved_value", self.reply(client.get_shell_msg, parent)["matches"])
        parent = client.inspect("saved_value", 11)
        self.assertTrue(self.reply(client.get_shell_msg, parent)["found"])

        local_input.write_text("updated")
        reply, output = self.execute(client, """
assert saved_value == 'first'
assert Path('../source.txt').read_text() == 'updated'
%pwd
Path('../source.txt').unlink()
raise ValueError('traceback-test')
""")
        self.assertEqual(reply["execution_count"], 2)
        self.assertEqual(reply["ename"], "ValueError")
        self.assertIn("traceback-test", "\n".join(reply["traceback"]))
        self.assertTrue(any(kind == "error" for kind, _ in output))
        self.assertFalse(local_input.exists())

        # Observe live streaming before the first execute reply, then interrupt.
        parent = client.execute("import time\nprint('running', flush=True)\nwhile True: time.sleep(0.1)")
        while True:
            message = client.get_iopub_msg(timeout=12)
            if message["parent_header"].get("msg_id") == parent and message["msg_type"] == "stream":
                self.assertEqual(message["content"]["text"], "running\n")
                break
        os.kill(process.pid, signal.SIGINT)
        self.assertEqual(self.reply(client.get_shell_msg, parent)["ename"], "KeyboardInterrupt")
        self.outputs(client, parent)

        kernel_id = self.ids["first"]["kernel_id"]
        self.shutdown(process, client, restart=True)
        process, client = self.connect()
        self.assertEqual(self.ids["first"]["kernel_id"], kernel_id)
        # Modify a synced artifact while the Python kernel is down. It stays local and is refreshed remotely.
        (self.workspace / "nested" / "checkpoint.bin").write_bytes(b"new local data")
        reply, _ = self.execute(client, """
from pathlib import Path
assert 'saved_value' not in globals()
assert Path('checkpoint.bin').read_bytes() == b'new local data'
""")
        self.assertEqual(reply.get("status"), "ok", reply)
        self.assertEqual(reply["execution_count"], 1)
        self.check_attached_console(client)
        self.shutdown(process, client, restart=False)
        self.assertEqual((self.workspace / "nested" / "checkpoint.bin").read_bytes(), b"new local data")
        self.assertIsNone(json.loads(self.assignment.read_text())["kernel_id"])

    def test_notebooks_share_files_but_not_python_state_or_lifecycle(self):
        process, first = self.connect()
        first_ids = self.ids["first"]
        reply, _ = self.execute(first, "only_here = 4")
        self.assertEqual(reply["status"], "ok", reply)
        # Even if the CLI has cached the first notebook's IDs, the second
        # launch must start an independent kernel on the same assignment.
        assignment = json.loads(self.assignment.read_text()) | first_ids
        self.assignment.write_text(json.dumps(assignment))
        other_process, second = self.connect("second")
        for field in ("kernel_id", "session_id"):
            self.assertNotEqual(first_ids[field], self.ids["second"][field])
        reply, _ = self.execute(second, """
assert 'only_here' not in globals()
only_here = 7
from pathlib import Path
Path('shared.txt').write_text('second')
""")
        self.assertEqual(reply["status"], "ok", reply)
        self.assertEqual(reply["execution_count"], 1)
        reply, _ = self.execute(first, """
from pathlib import Path
assert only_here == 4 and Path('shared.txt').read_text() == 'second'
""")
        self.assertEqual(reply["status"], "ok", reply)
        self.shutdown(process, first, restart=True)
        process, first = self.connect()
        self.assertEqual(self.ids["first"]["kernel_id"], first_ids["kernel_id"])
        self.peers["first"].send("drain")
        self.assertEqual(self.event("drained"), {"ok": True})
        self.shutdown(process, first, restart=False)
        reply, _ = self.execute(second, "assert only_here == 7")
        self.assertEqual(reply["status"], "ok", reply)
        self.shutdown(other_process, second, restart=False, slot="second")
        self.assertEqual(json.loads(self.assignment.read_text()), assignment)

    def test_ordinary_relative_io_and_cwd_survive_barriers(self):
        nested = self.workspace / "nested"
        (nested / "data.csv").write_text("x,y\n1,2\n")
        (nested / "settings_fixture.py").write_text("value = 7\n")
        (nested / "empty").mkdir()
        (nested / "binary").write_bytes(bytes(range(256)))
        process, client = self.connect()
        reply, _ = self.execute(client, """
from pathlib import Path
from importlib.util import find_spec
import os, settings_fixture
assert settings_fixture.value == 7
assert open('binary', 'rb').read() == bytes(range(256))
assert {'data.csv', 'empty', 'binary'} <= set(os.listdir())
if find_spec('pandas'):
    import pandas as pd
    assert pd.read_csv('data.csv').iloc[0, 1] == 2
if find_spec('numpy'):
    import numpy as np
    np.save('sample.npy', np.arange(6))
    assert np.load('sample.npy').sum() == 15
if find_spec('torch'):
    import torch
    torch.save(torch.ones(4), 'model.pt')
Path('binary').rename('renamed')
%cd empty
""")
        self.assertEqual(reply["status"], "ok", reply)
        self.assertFalse((nested / "binary").exists())
        self.assertEqual((nested / "renamed").read_bytes(), bytes(range(256)))
        (nested / "empty" / "new_module.py").write_text("answer = 42\n")
        reply, _ = self.execute(client, """
assert Path.cwd().name == 'empty'
import new_module
Path('answer').write_text(str(new_module.answer))
""")
        self.assertEqual(reply["status"], "ok", reply)
        self.assertEqual((nested / "empty/answer").read_text(), "42")
        self.shutdown(process, client, restart=False)

    def test_comm_buffers_round_trip_through_signed_channels(self):
        process, client = self.connect()
        reply, _ = self.execute(client, """
def echo(comm, open_msg):
    def receive(msg):
        comm.send(data=msg['content']['data'], buffers=msg['buffers'][::-1])
    comm.on_msg(receive)
get_ipython().kernel.comm_manager.register_target('echo', echo)
""")
        self.assertEqual(reply["status"], "ok", reply)
        opened = client.session.msg("comm_open", {"comm_id": "test", "target_name": "echo", "data": {}})
        client.shell_channel.send(opened)
        message = client.session.msg("comm_msg", {"comm_id": "test", "data": {"marker": "round-trip"}}, parent=opened)
        payload = [bytes(range(256)), b"\0\xffbinary"]
        message["buffers"] = payload
        client.shell_channel.send(message)
        while True:
            output = client.get_iopub_msg(timeout=12)
            if output["msg_type"] == "comm_msg" and output["content"]["comm_id"] == "test":
                break
        self.assertEqual(output["parent_header"]["msg_id"], message["msg_id"])
        self.assertEqual(output["parent_header"]["session"], client.session.session)
        self.assertEqual(output["content"]["data"], message["content"]["data"])
        self.assertEqual([bytes(b) for b in output["buffers"]], payload[::-1])
        self.shutdown(process, client, restart=False)

    def test_manager_can_interrupt_a_cell_after_stdin(self):
        process, client = self.connect()
        parent = client.execute("""
import time
value = input('value: ')
print(value, flush=True)
while True:
    time.sleep(0.1)
""", allow_stdin=True)
        request = self.reply(client.get_stdin_msg, parent, session=client.session.session)
        self.assertEqual(request["prompt"], "value: ")
        client.input("received")
        while True:
            output = client.get_iopub_msg(timeout=12)
            if output["parent_header"].get("msg_id") == parent and output["msg_type"] == "stream":
                self.assertEqual(output["content"]["text"], "received\n")
                break
        self.peers["first"].send("interrupt")
        self.assertEqual(self.reply(client.get_shell_msg, parent)["ename"], "KeyboardInterrupt")
        self.outputs(client, parent)
        reply, _ = self.execute(client, "assert value == 'received'")
        self.assertEqual(reply["status"], "ok", reply)
        self.shutdown(process, client, restart=False)

    def test_drain_interrupts_running_cell_and_aborts_waiting_cells(self):
        process, client = self.connect()
        running = client.execute("""
from pathlib import Path
import time
Path('before-interrupt').write_bytes(b'finished')
print('ready', flush=True)
while True:
    time.sleep(0.1)
""", stop_on_error=False)
        while True:
            message = client.get_iopub_msg(timeout=12)
            if message["parent_header"].get("msg_id") == running and message["msg_type"] == "stream":
                break
        self.event("busy")
        queued = client.execute("Path('queued').touch()")
        self.peers["first"].send("drain")
        self.event("idle")
        self.assertEqual(self.event("drained"), {"ok": True})
        self.assertEqual((self.workspace / "nested" / "before-interrupt").read_bytes(), b"finished")
        replies = {}
        while len(replies) < 2:
            message = client.get_shell_msg(timeout=12)
            replies[message["parent_header"]["msg_id"]] = message["content"]
        self.assertEqual(replies[running]["ename"], "KeyboardInterrupt")
        self.assertEqual(replies[queued]["status"], "aborted")
        reply, _ = self.execute(client, "Path('later').touch()")
        self.assertEqual(reply["status"], "aborted")
        self.shutdown(process, client, restart=False)
        self.assertFalse((self.workspace / "nested" / "queued").exists())
        self.assertFalse((self.workspace / "nested" / "later").exists())

    def check_attached_console(self, client):
        console = BlockingKernelClient(connection_file=client.connection_file)
        console.load_connection_file()
        console.start_channels()
        try:
            console.wait_for_ready(timeout=10)
            reply, _ = self.execute(console, "shared_value = 41; Path('from-terminal.txt').write_text('synced')")
            self.assertEqual(reply["status"], "ok", reply)
        finally:
            console.stop_channels()
        reply, _ = self.execute(client, "assert shared_value == 41")
        self.assertEqual(reply.get("status"), "ok", reply)
        self.assertEqual((self.workspace / "nested/from-terminal.txt").read_text(), "synced")


class BridgeFailureTest(unittest.TestCase):
    def test_failed_final_sync_does_not_authorize_release(self):
        from jupyterlab_colab.kernel import Bridge
        from jupyterlab_colab.workspace import WorkspaceError

        peer = Mock()
        peer.poll.return_value = ["drain"]
        remote = Mock()
        workspace = Mock()
        workspace.pull.side_effect = WorkspaceError("disk full")
        bridge = Bridge(Mock(session=Session()), remote, lambda: workspace, peer)
        bridge.workspace = workspace
        bridge.check_signals()
        bridge.drain_idle()
        peer.request.assert_called_once_with("drained", ok=False)
        remote.shutdown.assert_not_called()

    def test_disconnect_reports_inflight_failure_without_replaying(self):
        from jupyterlab_colab.kernel import Bridge
        from jupyterlab_colab.transport import ColabError

        local = Mock(session=Session())
        remote = Mock(connected=False)
        remote.receive.return_value = iter(())
        workspace = Mock()
        peer = Mock()
        peer.poll.return_value = []
        bridge = Bridge(local, remote, lambda: workspace, peer)
        request = local.session.msg("execute_request", {"code": "side_effect()"})
        ident = [b"frontend"]
        bridge.start_execution(ident, request)

        with self.assertRaisesRegex(ColabError, "not replayed"):
            bridge.run()

        remote.send.assert_called_once_with("shell", request)
        peer.request.assert_called_with("failed")
        workspace.pull.assert_not_called()
        replies = [message for (channel, message, route), _ in local.send.call_args_list
                   if channel == "shell" and route == ident]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0]["parent_header"]["msg_id"], request["msg_id"])
        self.assertEqual(replies[0]["content"]["status"], "error")


if __name__ == "__main__":
    unittest.main()
