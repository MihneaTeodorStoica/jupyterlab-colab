"""Exercise the private file channel without a server or a Google account."""

import base64
import hashlib
import io
import queue
import sys
import tempfile
import threading
import unittest
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from jupyter_client.session import Session
from jupyter_kernel_client.utils import deserialize_msg_from_ws_default, serialize_msg_to_ws_default

from jupyterlab_colab import transport
from jupyterlab_colab.mirror import RemoteWorkspace
from jupyterlab_colab.remote_fs import CHUNK
from jupyterlab_colab.transport import ColabError, Transport


def digest(data):
    return hashlib.sha256(data).hexdigest()


def checkpoint(*blocks):
    return b"".join(bytes([block]) * CHUNK for block in blocks) + b"tail"


class Inbox(queue.LifoQueue):
    # Reverse each window's replies to exercise ordered reconstruction.
    get_msg = queue.LifoQueue.get


class Kernel(Transport):
    """Use the real Transport and binary codec with in-memory WebSocket channels."""

    def __init__(self, mode="binary"):
        self.ws = SimpleNamespace(session=Session(), connection_ready=threading.Event())
        self.ws.connection_ready.set()
        for name in self.channels:
            setattr(self.ws, name + "_channel", Inbox())
        self.ws.shell_channel.send = self.dispatch
        self.parent_sessions = OrderedDict()
        self.mode = mode
        self.namespace = {}
        self.module = None
        self.operations = []
        self.executions = []
        self.peak = {"append": 0, "read": 0}
        self.bad_offset = self.corrupt = self.drop = self.reject = None
        self.dirty = []
        self.snapshot_override = None

    def close(self):
        if self.module is not None:
            self.module.mirror.close()
            sys.modules.pop(self.module.__name__, None)
            self.module = None

    def execute(self, request):
        content = request["content"]
        self.executions.append(content)
        if content["code"]:
            before = set(sys.modules)
            exec(content["code"], self.namespace)
            self.module = next(sys.modules[key] for key in sys.modules.keys() - before
                               if hasattr(sys.modules[key], "mirror"))
            # The fixture supplies the comm and dirty queue instead of IPython's IO loop.
            self.module.mirror.listen = lambda target: self.mode != "no-comm"
            self.module.mirror.barrier = lambda: self.dirty
        name, expression = next(iter(content["user_expressions"].items()))
        try:
            value = eval(expression, self.namespace)
            result = {"status": "ok", "data": {"text/plain": repr(value)}}
        except (ValueError, OSError):
            result = {"status": "error", "evalue": "private provider details"}
        reply = {"status": "ok", "user_expressions": {name: result}}
        self.ws.shell_channel.put(self.ws.session.msg("execute_reply", reply, parent=request))
        self.ws.iopub_channel.put(self.ws.session.msg("status", {"execution_state": "idle"}, parent=request))

    def event(self, data, *buffers):
        content = {"comm_id": self.comm_id, "data": data}
        message = self.ws.session.msg("comm_msg", content)
        if buffers:
            message["buffers"] = list(buffers)
            message = deserialize_msg_from_ws_default(serialize_msg_to_ws_default(message))
        self.ws.iopub_channel.put(message)

    def dispatch(self, message):
        if message.get("buffers"):
            message = deserialize_msg_from_ws_default(serialize_msg_to_ws_default(message))
        kind = message["msg_type"]
        content = message["content"]
        if kind == "execute_request":
            return self.execute(message)
        if kind == "comm_open":
            self.comm_id = content["comm_id"]
            if self.mode == "no-buffers":
                return self.event({"ready": True})
            return self.event({"ready": True}, b"colab")
        if kind == "comm_close":
            return self.close()

        data = content["data"]
        number, op, args = data["id"], data["op"], data["args"]
        self.operations.append((op, args))
        if op == self.reject:
            return self.event({"id": number, "error": "private provider details"})
        if op in self.peak:
            if self.drop == (op, args[1]):
                self.ws.connection_ready.clear()
                return
            self.peak[op] = max(self.peak[op], self.ws.iopub_channel.qsize() + 1)
        # Feed the exact payload received on the wire into the real file helper.
        call = self.module.mirror.call
        buffers = []
        if op == "append":
            block, = message["buffers"]
            value = call(op, *args, base64.b64encode(block).decode("ascii"))
        elif op == "snapshot" and self.snapshot_override is not None:
            value = self.snapshot_override
        elif op == "read":
            block = base64.b64decode(call(op, *args), validate=True)
            if self.corrupt == args[1]:
                block = b"!" + block[1:]
            buffers = [block]
            value = args[1]
        else:
            value = call(op, *args)
        if op == self.bad_offset:
            value += 1
        self.event({"id": number, "value": value}, *buffers)


class MirrorTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(transport, "REMOTE_ROOT", self.base))
        self.root = self.base / "colab-project-example"
        self.root.mkdir()
        self.target = self.base / "local-stage"
        self.events = []

    def connect(self, mode="binary"):
        self.kernel = Kernel(mode)
        self.addCleanup(self.kernel.close)
        mirror = RemoteWorkspace(self.kernel, "example", notify=lambda: self.events.append(True))
        self.addCleanup(mirror.close)
        return mirror

    def test_four_binary_chunks_in_flight_with_reversed_replies(self):
        mirror = self.connect()
        data = checkpoint(1, 2, 3, 4, 5)
        mirror.snapshot()
        mirror.upload(io.BytesIO(data), "model", digest(data))
        self.assertEqual((self.root / "model").read_bytes(), data)
        mirror.snapshot()
        mirror.download("model", self.target)
        self.assertEqual(self.target.read_bytes(), data)
        self.assertEqual(self.kernel.peak, {"append": 4, "read": 4})
        self.assertEqual((mirror.sent, mirror.received), (len(data), len(data)))
        self.assertEqual(len(self.kernel.executions), 1)
        self.assertFalse(self.kernel.executions[0]["store_history"])
        self.assertTrue(self.kernel.executions[0]["silent"])

    def test_only_one_changed_block_crosses_in_either_direction(self):
        old, new = checkpoint(1, 2, 3, 4), checkpoint(4, 2, 9, 1)
        (self.root / "model").write_bytes(old)
        mirror = self.connect()
        mirror.snapshot()
        mirror.upload(io.BytesIO(new), "model", digest(new))
        self.assertEqual((self.root / "model").read_bytes(), new)
        mirror.upload(io.BytesIO(new), "model", digest(new))
        mirror.snapshot()
        mirror.download("model", self.target, previous=io.BytesIO(old))
        self.assertEqual(self.target.read_bytes(), new)
        self.assertEqual((mirror.sent, mirror.received), (CHUNK, CHUNK))
        self.assertEqual([args[1] for op, args in self.kernel.operations if op == "read"], [2 * CHUNK])

    def test_reconnect_resumes_staged_upload_without_replacing_old_file_early(self):
        old, new = b"original", checkpoint(1, 2, 3, 4)
        path = self.root / "model"
        path.write_bytes(old)
        mirror = self.connect()
        mirror.snapshot()
        self.kernel.drop = "append", 2 * CHUNK
        with self.assertRaisesRegex(ColabError, "disconnected"):
            mirror.upload(io.BytesIO(new), "model", digest(new))
        self.assertEqual(path.read_bytes(), old)
        self.assertEqual(len(self.kernel.executions), 1)
        mirror = self.connect()
        mirror.snapshot()
        mirror.upload(io.BytesIO(new), "model", digest(new))
        self.assertEqual(mirror.sent, len(new) - 2 * CHUNK)
        self.assertEqual(path.read_bytes(), new)

    def test_corrupt_download_retains_verified_prefix_for_retry(self):
        data = checkpoint(1, 2, 3)
        (self.root / "model").write_bytes(data)
        mirror = self.connect()
        mirror.snapshot()
        self.kernel.corrupt = CHUNK
        with self.assertRaisesRegex(ColabError, "integrity"):
            mirror.download("model", self.target)
        self.assertEqual(self.target.read_bytes(), data[:CHUNK])
        self.kernel.corrupt = None
        self.kernel.operations.clear()
        mirror.download("model", self.target)
        self.assertEqual(self.target.read_bytes(), data)
        self.assertEqual([args[1] for op, args in self.kernel.operations if op == "read"],
                         [CHUNK, 2 * CHUNK, 3 * CHUNK])

    def test_wrong_acknowledgement_and_remote_errors_do_not_publish_or_downgrade(self):
        mirror = self.connect()
        mirror.snapshot()
        data = b"updated"
        self.kernel.bad_offset = "append"
        with self.assertRaisesRegex(ColabError, "offset"):
            mirror.upload(io.BytesIO(data), "model", digest(data))
        self.kernel.bad_offset = None
        self.kernel.reject = "publish"
        with self.assertRaises(ColabError) as failed:
            mirror.upload(io.BytesIO(data), "model", digest(data))
        self.assertNotIn("private provider", str(failed.exception))
        self.assertFalse((self.root / "model").exists())
        self.assertNotIn("model", mirror.digests)
        self.assertEqual(len(self.kernel.executions), 1)

    def test_incremental_snapshot_removes_only_the_changed_subtree(self):
        subtree = self.root / "nested"
        subtree.mkdir()
        (subtree / "old").write_bytes(b"old")
        (self.root / "keep").write_bytes(b"other")
        mirror = self.connect()
        snapshot = mirror.snapshot({"nested"})
        self.assertIn("keep", snapshot)
        (subtree / "old").unlink()
        subtree.rmdir()
        self.kernel.operations.clear()
        self.kernel.event({"dirty": ["nested"]})
        mirror.poll()
        self.assertEqual(self.events, [True])
        self.assertEqual(self.kernel.operations, [])
        self.kernel.dirty = ["other"]
        dirty = mirror.barrier()
        self.assertEqual(dirty, {"nested", "other"})
        self.assertEqual(mirror.snapshot(dirty), {"keep": digest(b"other")})
        self.assertEqual(self.kernel.operations, [("barrier", []), ("snapshot", [["nested", "other"]])])
        self.assertIn("nested/old", snapshot)
        self.kernel.event({"dirty": None})
        self.assertIsNone(mirror.barrier())
        mirror.mkdir("empty")
        self.assertEqual(mirror.digests["empty"], "dir")
        mirror.delete("empty")
        self.assertFalse((self.root / "empty").exists())

    def test_unrelated_partial_response_cannot_replace_the_cached_manifest(self):
        mirror = self.connect()
        self.kernel.snapshot_override = {str(i): digest(b"data") for i in range(1000)}
        original = mirror.snapshot()
        self.kernel.operations.clear()
        self.assertEqual(mirror.snapshot(set()), original)
        self.assertEqual(self.kernel.operations, [])
        self.kernel.snapshot_override = {"unrequested": digest(b"data")}
        with self.assertRaises(ColabError):
            mirror.snapshot({"0"})
        self.assertEqual(mirror.digests, original)
        self.kernel.event({"dirty": ["../outside"]})
        with self.assertRaises(ColabError):
            mirror.poll()

    def test_wrong_read_offset_does_not_replace_verified_local_data(self):
        data = checkpoint(1, 2)
        (self.root / "model").write_bytes(data)
        self.target.write_bytes(data[:CHUNK] + b"bad tail")
        mirror = self.connect()
        mirror.snapshot()
        self.kernel.bad_offset = "read"
        with self.assertRaises(ColabError):
            mirror.download("model", self.target)
        self.assertEqual(self.target.read_bytes(), data[:CHUNK])
        self.assertEqual(len(self.kernel.executions), 1)

    def test_partial_local_file_cannot_be_published_under_an_old_digest(self):
        mirror = self.connect()
        mirror.snapshot()
        original = b"original"
        with self.assertRaisesRegex(ColabError, "changed"):
            mirror.upload(io.BytesIO(b"new"), "model", digest(original))
        self.assertFalse((self.root / "model").exists())
        mirror.upload(io.BytesIO(original), "model", digest(original))
        self.assertEqual((self.root / "model").read_bytes(), original)
        self.assertIn("discard", [op for op, args in self.kernel.operations])

    def test_compatibility_requires_failed_negotiation_and_preserves_binary_bytes(self):
        for mode, data in (("no-buffers", b"\x00\xff" * 1000), ("no-comm", b"")):
            with self.subTest(mode=mode):
                mirror = self.connect(mode)
                mirror.snapshot()
                mirror.upload(io.BytesIO(data), mode, digest(data))
                mirror.snapshot()
                mirror.download(mode, self.target)
                self.assertEqual(self.target.read_bytes(), data)
                self.assertEqual((mirror.sent, mirror.received), (len(data), len(data)))
                self.assertEqual(self.kernel.operations, [])
                self.assertTrue(all(msg["silent"] and not msg["store_history"]
                                    for msg in self.kernel.executions))
