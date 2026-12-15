"""Synchronize a workspace over a private channel on a managed Jupyter kernel."""

import ast
import base64
import hashlib
import json
import os
import re
import time
import uuid
from collections import deque
from importlib.resources import files
from pathlib import Path

from jupyter_client.session import Session

from . import transport as channels
from .remote_fs import CHUNK, excluded
from .transport import ColabError, Transport, wait_for_reply


_SHA256 = re.compile(r"[0-9a-f]{64}")
_DISCONNECTED = "Colab disconnected during synchronization. Reconnect and retry the sync."
_INVALID = "Colab returned invalid workspace data. Check the runtime and retry the sync."
_FAILED = "Colab could not complete a workspace operation. Check the files and available disk space, then retry."


def _digest(value):
    return isinstance(value, str) and _SHA256.fullmatch(value)


def _path(name):
    return isinstance(name, str) and "\0" not in name and all(
        part and not excluded(part) for part in name.split("/")
    )


def _paths(value):
    if value is None:
        return None
    if not isinstance(value, list) or not all(map(_path, value)):
        raise ColabError(_INVALID)
    return set(value)


def _affected(name, dirty):
    while name:
        if name in dirty:
            return True
        name = name.rpartition("/")[0]
    return False


class RemoteWorkspace:
    """One independent file-operation channel. Never change cwd after attachment."""

    def __init__(self, transport: Transport, key: str, cwd: str | None = None,
                 tick=lambda: None, notify=lambda: None):
        self.transport = transport
        self.tick = tick
        self.notify = notify
        self.sent = self.received = 0
        self.digests = {}
        self._scanned = False
        self._dirty = set()
        self._pending = {}
        self._sequence = 0
        self._ready = None
        self._closed = False
        self._comm = False
        self._id = "jlcolab-" + uuid.uuid4().hex
        self._session = Session(session=self._id, metadata={"jupyterlab_colab": True})

        module = "_" + self._id.replace("-", "_")
        lookup = f"__import__('sys').modules[{module!r}]"
        self._operation = f"{lookup}.mirror.call"
        root = str(channels.REMOTE_ROOT / f"colab-project-{key}")
        source = files(__package__).joinpath("remote_fs.py").read_text(encoding="utf-8")
        bootstrap = (
            f"exec(compile({source!r}, '<Colab workspace>', 'exec'), "
            f"__import__('sys').modules.setdefault({module!r}, "
            f"__import__('types').ModuleType({module!r})).__dict__)\n"
            f"{lookup}.mirror = {lookup}.Mirror({root!r})"
        )
        result = self._execute(
            f"({self._operation}('enter', {cwd!r}), {self._operation}('listen', {self._id!r}))",
            bootstrap,
        )
        if not isinstance(result, list) or len(result) != 2 or type(result[1]) is not bool:
            raise ColabError(_INVALID)
        try:
            self.generation = uuid.UUID(hex=result[0]).hex
        except (ValueError, AttributeError, TypeError):
            raise ColabError("Colab returned an invalid workspace generation.") from None
        if result[1]:
            self._comm = True
            self._send("comm_open", {}, target_name=self._id)
            self._wait(lambda: self._ready is not None, 5)
        # Never switch transports in the middle of a transfer, even on timeout.
        self.binary = self._ready is True

    def _execute(self, expression, code=""):
        request = self._session.msg("execute_request", content={
            "code": code, "silent": True, "store_history": False,
            "allow_stdin": False, "stop_on_error": False,
            "user_expressions": {"workspace": f"__import__('json').dumps({expression})"},
        })
        reply = wait_for_reply(self.transport, request, self._message, self.tick)
        try:
            result = reply["user_expressions"]["workspace"]
            if reply["status"] != "ok" or result["status"] != "ok":
                raise ColabError(_FAILED)
            return json.loads(ast.literal_eval(result["data"]["text/plain"]))
        except (KeyError, SyntaxError, ValueError, TypeError, RecursionError):
            raise ColabError(_FAILED) from None

    def _send(self, kind, data, buffer=None, **fields):
        msg = self._session.msg(kind, content={"comm_id": self._id, "data": data, **fields})
        if buffer is not None:
            msg["buffers"] = [buffer]
        self.transport.send("shell", msg)

    def _message(self, channel, message):
        if channel != "iopub" or message["content"].get("comm_id") != self._id:
            return
        if message["msg_type"] == "comm_close":
            self._comm = False
            if self._ready is None:
                self._ready = False
                return
            self._closed = True
            raise ColabError(_DISCONNECTED)
        if message["msg_type"] != "comm_msg":
            return
        data = message["content"].get("data")
        buffers = message.get("buffers", [])
        if not isinstance(data, dict) or not isinstance(buffers, (list, tuple)):
            raise ColabError(_INVALID)
        if "dirty" in data:
            dirty = _paths(data["dirty"])
            if dirty is None:
                self._dirty = None
            elif self._dirty is not None:
                self._dirty.update(dirty)
            self.notify()
        elif "ready" in data and self._ready is None:
            self._ready = data["ready"] is True and len(buffers) == 1 and buffers[0] == b"colab"
        else:
            number = data.get("id")
            if type(number) is not int or not 0 < number <= self._sequence:
                raise ColabError(_INVALID)
            if number not in self._pending:
                return  # A late reply to an interrupted transfer.
            if "error" in data:
                raise ColabError(_FAILED)
            if "value" not in data or self._pending[number] is not None:
                raise ColabError(_INVALID)
            self._pending[number] = data["value"], buffers

    def _check(self):
        if self._closed or not self.transport.connected:
            raise ColabError(_DISCONNECTED)

    def poll(self):
        """Dispatch queued changes without sending a kernel request."""
        self._check()
        for channel, message in self.transport.receive():
            self._message(channel, message)
        self._check()

    def _wait(self, done, timeout):
        deadline = time.monotonic() + timeout
        while not done():
            self.tick()
            self.poll()
            if done():
                break
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.005)
        return True

    def _request(self, operation, *args, buffer=None):
        self.tick()
        self._check()
        self._sequence += 1
        number = self._sequence
        if self.binary:
            self._pending[number] = None
            self._send("comm_msg", {"id": number, "op": operation, "args": list(args)}, buffer)
        else:
            if buffer is not None:
                args = (*args, base64.b64encode(buffer).decode("ascii"))
            value = self._execute(f"{self._operation}({operation!r}, *{args!r})")
            buffers = []
            if operation == "read":
                try:
                    buffers = [base64.b64decode(value, validate=True)]
                except (ValueError, TypeError):
                    raise ColabError(_INVALID) from None
                value = args[1]
            self._pending[number] = value, buffers
        if buffer is not None:
            self.sent += len(buffer)
        return number

    def _result(self, number, *, offset=None):
        if not self._wait(lambda: self._pending[number] is not None, 90):
            raise ColabError("Colab did not confirm a workspace operation in time. Check the runtime and retry.")
        value, buffers = self._pending.pop(number)
        if offset is None:
            if buffers:
                raise ColabError(_INVALID)
            return value
        if (type(value) is not int or value != offset or len(buffers) != 1
                or not isinstance(buffers[0], (bytes, bytearray, memoryview)) or len(buffers[0]) > CHUNK):
            raise ColabError(_INVALID)
        self.received += len(buffers[0])
        return buffers[0]

    def _call(self, operation, *args):
        try:
            return self._result(self._request(operation, *args))
        finally:
            self._pending.clear()

    def _window(self, requests):
        """Submit up to four blocks ahead. Consume acknowledgements in file order."""
        pending = deque()
        try:
            for item in requests:
                pending.append(item)
                if len(pending) == (4 if self.binary else 1):
                    yield pending.popleft()
            yield from pending
        finally:
            self._pending.clear()

    def barrier(self) -> set[str] | None:
        dirty = _paths(self._call("barrier"))
        events, self._dirty = self._dirty, set()
        if events is None or dirty is None:
            return None
        events.update(dirty)
        return events

    def snapshot(self, dirty=None):
        if not self._scanned:
            dirty = None
        if dirty is not None and not dirty:
            return self.digests.copy()
        changes = self._call("snapshot", None if dirty is None else sorted(dirty))
        if not isinstance(changes, dict) or any(
            not _path(name) or (value != "dir" and not _digest(value))
            or (dirty is not None and not _affected(name, dirty))
            for name, value in changes.items()
        ):
            raise ColabError(_INVALID)
        if dirty is None:
            self.digests = changes
        else:
            removed = [name for name in self.digests if _affected(name, dirty) and name not in changes]
            for name in removed:
                del self.digests[name]
            self.digests.update(changes)
        self._scanned = True
        return self.digests.copy()

    def _blocks(self, operation, *args):
        hashes = self._call(operation, *args)
        if not isinstance(hashes, list) or not all(map(_digest, hashes)):
            raise ColabError(_INVALID)
        return hashes

    def upload(self, local, relative, digest):
        old = self.digests.get(relative)
        if old == digest:
            return
        transfer = uuid.uuid5(uuid.UUID(hex=self.generation), relative + "\0" + digest).hex
        checksum = hashlib.sha256()
        offset = 0
        for block in self._blocks("resume", transfer):
            self.tick()
            data = local.read(CHUNK)
            if not data or hashlib.sha256(data).hexdigest() != block:
                self._call("discard", transfer)
                local.seek(0)
                checksum = hashlib.sha256()
                offset = 0
                break
            checksum.update(data)
            offset += len(data)
        available = {}
        if old is not None:
            blocks = self._blocks("blocks", relative, old)
            available = {block: i * CHUNK for i, block in enumerate(blocks)}

        def requests(position):
            while True:
                data = local.read(CHUNK)
                if not data and position:
                    return
                checksum.update(data)
                block = hashlib.sha256(data).hexdigest() if available else None
                if block in available:
                    number = self._request("reuse", transfer, position, relative, available[block], block)
                    yield number, len(data)
                else:
                    number = self._request("append", transfer, position, buffer=data)
                    yield number, position + len(data)
                position += len(data)
                if len(data) < CHUNK:
                    return

        for number, expected in self._window(requests(offset)):
            acknowledged = self._result(number)
            if type(acknowledged) is not int or acknowledged != expected:
                raise ColabError("Colab did not confirm the upload offset. Retry the sync.")
        if checksum.hexdigest() != digest:
            raise ColabError("The local file changed during upload. Save the file and retry the sync.")
        self._call("publish", transfer, relative, old, digest)
        self.digests[relative] = digest

    def download(self, relative, local_temp: Path, previous=None):
        digest = self.digests[relative]
        blocks = self._blocks("blocks", relative, digest)
        checksum = hashlib.sha256()
        fd = os.open(local_temp, os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "r+b") as out:
            # Keep only the verified prefix of an interrupted download.
            start = 0
            for block in blocks:
                self.tick()
                data = out.read(CHUNK)
                if not data or hashlib.sha256(data).hexdigest() != block:
                    out.seek(start * CHUNK)
                    break
                checksum.update(data)
                start += 1
            out.truncate()
            available = {}
            if previous is not None and start < len(blocks):
                previous.seek(0)
                while data := previous.read(CHUNK):
                    self.tick()
                    available[hashlib.sha256(data).hexdigest()] = previous.tell() - len(data)

            def requests():
                for index in range(start, len(blocks)):
                    source = available.get(blocks[index])
                    if source is None:
                        yield self._request("read", relative, index * CHUNK)
                    else:
                        self.tick()
                        previous.seek(source)
                        yield previous.read(CHUNK)

            for index, item in enumerate(self._window(requests()), start):
                data = self._result(item, offset=index * CHUNK) if isinstance(item, int) else item
                if (not data or (index + 1 < len(blocks) and len(data) != CHUNK)
                        or hashlib.sha256(data).hexdigest() != blocks[index]):
                    raise ColabError("A workspace block failed its integrity check. Retry the sync.")
                out.write(data)
                checksum.update(data)
        if checksum.hexdigest() != digest:
            raise ColabError("The download failed its integrity check. Retry the sync.")
        self._call("verify", relative, digest)

    def mkdir(self, relative):
        self._call("mkdir", relative)
        self.digests[relative] = "dir"

    def delete(self, relative):
        self._call("delete", relative, self.digests[relative])
        del self.digests[relative]

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self.transport.connected:
            if self._comm:
                self._send("comm_close", {})
            else:
                self._execute(f"{self._operation}('close')")
