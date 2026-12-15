"""Jupyter's local, signed ZMQ channels bridged to the managed Colab kernel."""

import argparse
import json
import logging
import os
import signal
import sys
import threading
from collections import deque
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

import zmq
from jupyter_client.session import Session

from .ipc import Peer
from . import transport
from .transport import ColabError, Transport, wait_for_reply
from .workspace import WorkspaceError


class StopBridge(Exception):
    pass


class LocalChannels:
    def __init__(self, config, context):
        if config["transport"] != "tcp" or config["ip"] != "127.0.0.1" or not config["key"]:
            raise ColabError("The Colab kernelspec requires signed TCP channels bound to 127.0.0.1.")
        self.session = Session(key=config["key"].encode(), signature_scheme=config["signature_scheme"])
        self.sockets = {}
        self.poller = zmq.Poller()
        for name in ("shell", "stdin", "control", "iopub"):
            socket = context.socket(zmq.PUB if name == "iopub" else zmq.ROUTER)
            socket.bind(f"tcp://127.0.0.1:{config[f'{name}_port']}")
            self.sockets[name] = socket
            if name != "iopub":
                self.poller.register(socket, zmq.POLLIN)
        self.stop = threading.Event()
        self.heartbeat = threading.Thread(target=self._heartbeat, args=(context, config["hb_port"]))
        self.heartbeat.start()

    def _heartbeat(self, context, port):
        with context.socket(zmq.REP) as socket:
            socket.bind(f"tcp://127.0.0.1:{port}")
            while not self.stop.is_set():
                if socket.poll(100):
                    socket.send_multipart(socket.recv_multipart())

    def receive(self, timeout):
        ready = dict(self.poller.poll(timeout))
        for channel in ("control", "stdin", "shell"):
            socket = self.sockets[channel]
            if socket not in ready:
                continue
            for _ in range(64):
                try:
                    frames = socket.recv_multipart(zmq.NOBLOCK)
                except zmq.Again:
                    break
                try:
                    ident, body = self.session.feed_identities(frames)
                    message = self.session.deserialize(body)
                except (ValueError, KeyError, TypeError):
                    continue  # Malformed or unauthenticated local traffic.
                yield channel, ident, message

    def send(self, channel, message, ident):
        self.session.send(self.sockets[channel], message, ident=ident, buffers=message.get("buffers"))

    def close(self):
        self.stop.set()
        self.heartbeat.join()
        for socket in self.sockets.values():
            socket.close(linger=200)


@dataclass
class Execution:
    ident: list
    request: dict
    reply: dict | None = None
    idle: dict | None = None

    @property
    def msg_id(self):
        return self.request["header"]["msg_id"]


class Barriers:
    """Ask the coordinator to reconcile without changing the user's working directory."""

    def __init__(self, bridge, config):
        self.bridge = bridge
        self.cwd = transport.REMOTE_ROOT / f"colab-project-{config['key']}" / config['cwd']

    def push(self):
        self.bridge.peer.request("sync")
        if self.cwd is not None:
            self.bridge.hidden_execute(f"__import__('os').chdir({str(self.cwd)!r})", "True")
            self.cwd = None

    def pull(self):
        self.bridge.peer.request("sync")


class Bridge:
    def __init__(self, local, remote, new_workspace, peer):
        self.local = local
        self.remote = remote
        self.new_workspace = new_workspace
        self.workspace = None
        self.peer = peer
        self.peer.tick = self.sync_tick
        self.draining = False
        self.drain_pending = False
        self.active = None
        self.pending = deque()
        self.routes = {}
        self.execution_count = 0
        self.syncing = False
        self.interrupted = False
        self.stopping = False

    def send(self, channel, message, ident=None):
        if channel == "iopub":
            ident = f"kernel.colab.{message['header']['msg_type']}".encode()
        self.local.send(channel, message, ident)

    def build(self, msg_type, parent, content):
        return self.local.session.msg(msg_type, content=content, parent=parent)

    def status(self, request, state):
        self.send("iopub", self.build("status", request, {"execution_state": state}))

    def error(self, execution, exc):
        error = {"ename": type(exc).__name__, "evalue": str(exc), "traceback": [str(exc)]}
        self.send("iopub", self.build("error", execution.request, error))
        self.send("shell", self.build("execute_reply", execution.request, {
            **error, "status": "error", "execution_count": self.execution_count,
        }), execution.ident)
        self.status(execution.request, "idle")
        self.abort_queued(execution)

    def abort(self, ident, message):
        self.send("shell", self.build("execute_reply", message, {"status": "aborted"}), ident)
        self.status(message, "idle")

    def abort_queued(self, execution=None):
        if execution and not execution.request["content"].get("stop_on_error", True):
            return
        remaining = deque()
        while self.pending:
            channel, ident, message = self.pending.popleft()
            if channel == "shell" and message["msg_type"] == "execute_request":
                self.abort(ident, message)
            else:
                remaining.append((channel, ident, message))
        self.pending = remaining

    def hidden_execute(self, code, expression):
        request = self.local.session.msg("execute_request", content={
            "code": code, "silent": True, "store_history": False,
            "allow_stdin": False, "stop_on_error": False,
            "user_expressions": {"colab_workspace": expression},
        })
        reply = wait_for_reply(self.remote, request, self.from_remote, self.sync_tick)
        result = reply.get("user_expressions", {}).get("colab_workspace", reply)
        if result.get("status") != "ok":
            raise ColabError("Colab could not enter the mirrored directory. Check Sync Now.")
        try:
            return result["data"]["text/plain"]
        except KeyError:
            raise ColabError("Colab returned no workspace operation result.") from None

    def start_execution(self, ident, message):
        self.status(message, "busy")
        self.active = execution = Execution(ident, message)
        self.syncing = True
        try:
            self.peer.request("busy")
            if self.workspace is None:
                self.workspace = self.new_workspace()
            self.workspace.push()
            # A drain can arrive while a transfer is in progress.
            self.check_signals()
            if self.draining:
                self.abort(ident, message)
            else:
                self.remote.send("shell", message)
                return
        except (WorkspaceError, ColabError, OSError) as exc:
            self.error(execution, exc)
        finally:
            self.syncing = False
        self.peer.request("idle")
        self.active = None

    def finish_execution(self):
        execution = self.active
        self.execution_count = execution.reply["content"].get("execution_count", self.execution_count)
        self.syncing = True
        try:
            self.workspace.pull()
        except (WorkspaceError, ColabError, OSError) as exc:
            self.error(execution, exc)
            synced = False
        else:
            self.send("shell", execution.reply, execution.ident)
            self.send("iopub", execution.idle)
            if execution.reply["content"]["status"] == "error":
                self.abort_queued(execution)
            synced = True
        finally:
            self.syncing = False
        self.peer.request("idle")
        self.active = None
        if self.drain_pending:
            self.report_drained(synced)

    def report_drained(self, ok):
        self.drain_pending = False
        self.peer.request("drained", ok=ok)

    def drain_idle(self):
        self.syncing = True
        try:
            if self.workspace is not None:
                self.workspace.pull()
        except (WorkspaceError, ColabError, OSError):
            self.report_drained(False)
        else:
            self.report_drained(True)
        finally:
            self.syncing = False

    def from_remote(self, channel, message):
        parent = message["parent_header"].get("msg_id")
        if (str(message["parent_header"].get("session", "")).startswith("jlcolab-")
                or str(message["content"].get("comm_id", "")).startswith("jlcolab-")):
            return
        kind = message["msg_type"]
        active = self.active
        if active is not None and parent == active.msg_id:
            if channel == "shell" and kind == "execute_reply":
                active.reply = message
                return
            if channel == "iopub" and kind == "status":
                state = message["content"].get("execution_state")
                if state == "idle":
                    active.idle = message
                if state in ("idle", "busy"):
                    return
            if channel == "stdin":
                self.send(channel, message, active.ident)
        if channel == "iopub":
            self.send(channel, message)
        elif channel in ("shell", "control") and parent in self.routes:
            self.send(channel, message, self.routes.pop(parent))

    def interrupt(self):
        try:
            self.remote.interrupt()
        except Exception as exc:
            detail = str(exc) if isinstance(exc, ColabError) else type(exc).__name__
            return {"status": "error", "ename": "ColabInterruptError", "evalue": detail, "traceback": []}
        return {"status": "ok"}

    def from_local(self, channel, ident, message):
        kind = message["msg_type"]
        if channel == "control" and kind == "shutdown_request":
            restart = bool(message["content"].get("restart"))
            try:
                self.remote.shutdown(restart)
                reply = {"status": "ok", "restart": restart}
            except Exception as exc:
                reason = str(exc) if isinstance(exc, ColabError) else type(exc).__name__
                detail = f"Colab kernel shutdown failed: {reason} Check the CLI runtime status."
                print(detail, file=sys.stderr, flush=True)
                reply = {"status": "error", "restart": restart, "ename": "ColabError", "evalue": detail, "traceback": []}
            self.peer.request("shutdown", restart=restart, ok=reply["status"] == "ok")
            self.send(channel, self.build("shutdown_reply", message, reply), ident)
            raise StopBridge
        if channel == "control" and kind == "interrupt_request":
            self.send(channel, self.build("interrupt_reply", message, self.interrupt()), ident)
        elif channel == "shell" and kind == "execute_request" and self.draining:
            self.abort(ident, message)
        elif channel == "shell" and ((self.active is not None and kind == "execute_request") or self.syncing):
            self.pending.append((channel, ident, message))
        elif channel == "shell" and kind == "execute_request":
            self.start_execution(ident, message)
        else:
            if kind.endswith("_request") and channel != "stdin":
                if len(self.routes) == 1024:
                    self.routes.pop(next(iter(self.routes)))
                self.routes[message["header"]["msg_id"]] = ident
            self.remote.send(channel, message)

    def check_signals(self):
        if self.stopping:
            raise StopBridge
        for command in self.peer.poll():
            if command == "interrupt":
                self.interrupted = True
            elif command == "drain":
                self.draining = self.drain_pending = True
                self.abort_queued()
                if self.active is not None and not self.syncing and self.active.idle is None:
                    self.interrupted = True
        if self.interrupted:
            self.interrupted = False
            reply = self.interrupt()
            if self.syncing:
                raise ColabError("Workspace synchronization interrupted. Check the workspace before rerunning the cell.")
            if reply["status"] == "error":
                print(f"Colab interrupt failed: {reply['evalue']}", file=sys.stderr, flush=True)

    def sync_tick(self):
        self.check_signals()
        for channel, ident, message in self.local.receive(0):
            self.from_local(channel, ident, message)

    def run(self):
        while True:
            self.check_signals()
            for channel, message in self.remote.receive():
                self.from_remote(channel, message)
            if not self.remote.connected:
                error = ColabError("Colab disconnected. Execution was not replayed. Check Manage Runtimes and reconnect.")
                if self.active is not None:
                    self.error(self.active, error)
                self.peer.request("failed")
                raise error
            if self.active is not None and self.active.reply is not None and self.active.idle is not None:
                self.finish_execution()
            if self.drain_pending and self.active is None:
                self.drain_idle()
            while self.pending and self.active is None:
                self.from_local(*self.pending.popleft())
            for channel, ident, message in self.local.receive(10):
                self.from_local(channel, ident, message)


@contextmanager
def attachment(peer):
    while True:
        config = peer.request("config")
        try:
            remote = Transport(config["name"], endpoint=config["endpoint"], **config["ids"])
        except ColabError:
            if peer.request("refused").get("retry") is True:
                continue
            raise
        # The provider can return another notebook's kernel. Close only this
        # socket until the manager has accepted the actual IDs.
        with closing(remote):
            result = peer.request(
                "attached", kernel_id=remote.client.id, session_id=remote.ws.session.session,
            )
            if result.get("retry") is True:
                continue
            yield remote, config
            return


def run(connection, *, peer=None):
    os.umask(0o077)
    with closing(peer if peer is not None else Peer.from_env()) as peer, zmq.Context() as context:
        channels = LocalChannels(json.loads(connection.read_text(encoding="utf-8")), context)
        with closing(channels), attachment(peer) as (remote, config):
            root = Path(config["folder"])
            private = Path(config["private"])
            if not root.is_relative_to(private.parent) or root / config["cwd"] != Path.cwd():
                raise ColabError("This notebook must be inside the authorized workspace.")

            bridge = Bridge(channels, remote, lambda: Barriers(bridge, config), peer)

            def signal_handler(signum, _frame):
                if signum == signal.SIGINT:
                    # Jupyter sends SIGINT before every shutdown request, even
                    # after a successful drain. Do not interrupt an idle VM.
                    if not bridge.draining or bridge.active is not None:
                        bridge.interrupted = True
                else:
                    bridge.stopping = True

            signal.signal(signal.SIGINT, signal_handler)
            signal.signal(signal.SIGTERM, signal_handler)
            with suppress(StopBridge):
                bridge.run()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("connection_file", type=Path)
    args = parser.parse_args()
    # Upstream debug messages can include token-bearing URLs. Our errors are explicit.
    logging.disable(logging.CRITICAL)
    try:
        run(args.connection_file)
    except (ColabError, WorkspaceError, OSError, KeyError, ValueError) as exc:
        sys.exit(f"Colab kernel: {exc}")


if __name__ == "__main__":
    main()
