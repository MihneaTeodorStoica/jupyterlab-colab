"""Attach to a named CLI runtime using the pinned CLI's kernel client."""

import queue
import time
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

from websocket import WebSocketException


REMOTE_ROOT = Path("/content")


class ColabError(RuntimeError):
    pass


class Transport:
    channels = ("iopub", "shell", "stdin", "control")

    def __init__(self, name, *, endpoint, kernel_id=None, session_id=None):
        # The provisioner sets the private CLI home and ADC path before launch.
        from colab_cli.auth import AuthProvider
        from colab_cli.common import state
        from colab_cli.runtime import ColabRuntime

        state.auth_provider = AuthProvider.ADC
        self.state = state
        self.name = name
        self.remote = self.ws = None
        self.parent_sessions = OrderedDict()
        try:
            self.assignment = state.get_session(name, ignore_missing_session=True)
            if self.assignment is None:
                raise ColabError("No live Colab session. Select Manage Runtimes to reconnect.")

            assignment = self.assignment
            if assignment.endpoint != endpoint:
                raise ColabError("The CLI session changed while attaching. Reconnect to the intended session.")
            # A CLI session names the VM, not a notebook. Only the server knows
            # which kernel and channel session belong to a restarting notebook.
            self.remote = ColabRuntime(
                assignment.url, assignment.token, kernel_id=kernel_id, session_id=session_id,
            )
            self.client = self.remote.kernel_client
            self.manager = self.client._manager
            self.ws = self.manager.client
            if not self.connected:
                raise ColabError("Colab did not open its kernel channel. Check Manage Runtimes.")
        except ColabError:
            self.close()
            raise
        except (Exception, SystemExit) as exc:
            self.close()
            # Requests/WebSocket exceptions can embed a credential-bearing URL.
            raise ColabError(
                f"Could not attach to Colab session {name!r} ({type(exc).__name__}). "
                "Check Manage Runtimes and sign in again if necessary."
            ) from None

    @property
    def connected(self):
        return self.ws.connection_ready.is_set()

    def send(self, channel, message):
        header = message["header"]
        local_session = header["session"]
        remote_session = self.ws.session.session
        if local_session != remote_session or message.get("buffers"):
            # Colab requires the session ID from the WebSocket handshake.
            # The pinned binary codec mutates the header date in place and
            # does not convert the parent's datetime before JSON encoding.
            message = {**message, "header": {**header, "session": remote_session}}
            if message.get("buffers"):
                parent = message["parent_header"]
                if isinstance(date := parent.get("date"), datetime):
                    message["parent_header"] = {**parent, "date": date.isoformat()}
        try:
            getattr(self.ws, f"{channel}_channel").send(message)
        except Exception as exc:
            raise ColabError(
                f"Colab kernel channel send failed ({type(exc).__name__}). Execution was not replayed."
            ) from None
        if local_session != remote_session:
            self.parent_sessions[header["msg_id"]] = local_session
            if len(self.parent_sessions) > 4096:
                self.parent_sessions.popitem(last=False)

    def receive(self):
        # Bound each drain so continuous output cannot starve local control messages.
        for name in self.channels:
            channel = getattr(self.ws, f"{name}_channel")
            for _ in range(32):
                try:
                    message = channel.get_msg(timeout=0)
                except queue.Empty:
                    break
                parent = message["parent_header"]
                if parent.get("session") == self.ws.session.session:
                    msg_id = parent.get("msg_id")
                    local_session = self.parent_sessions.get(msg_id)
                    if local_session is not None:
                        # Keep the original parent ID and session visible to Lab.
                        parent["session"] = local_session
                        self.parent_sessions.move_to_end(msg_id)
                yield name, message

    def lifecycle_manager(self):
        # Refresh via the CLI before REST calls; a long-lived socket can outlast
        # the credentials it originally used. Don't replace its live channels.
        try:
            assignment = self.state.get_session(self.name, ignore_missing_session=True)
        except (Exception, SystemExit) as exc:
            raise ColabError(f"Colab session refresh failed ({type(exc).__name__}). Sign in again.") from None
        if assignment is None or assignment.endpoint != self.assignment.endpoint:
            raise ColabError("The original Colab runtime is no longer assigned.")
        if assignment.token == self.assignment.token and assignment.url == self.assignment.url:
            return self.manager

        from jupyter_kernel_client.manager import KernelHttpManager

        return KernelHttpManager(
            server_url=assignment.url, token=assignment.token, kernel_id=self.client.id,
            headers={
                "X-Colab-Client-Agent": "colab-cli",
                "X-Colab-Runtime-Proxy-Token": assignment.token,
            },
        )

    def interrupt(self):
        self.lifecycle_manager().interrupt_kernel(timeout=10)

    def shutdown(self, restart):
        manager = self.lifecycle_manager()
        # The REST operation can invalidate manager.client. Retire our socket
        # first, while the managed kernel can still answer the close frame.
        self.close()
        if restart:
            manager.restart_kernel(timeout=10)
        else:
            manager.shutdown_kernel(now=True, timeout=10)
            # The upstream manager can swallow a transport error during DELETE.
            if manager.is_alive(timeout=10):
                raise ColabError("Colab did not confirm kernel shutdown.")

    def close(self):
        if self.remote is None:
            return
        # WebSocketApp.close() reads the reply itself. With a live reader that
        # races its selector and can strand the thread for the 10 s poll timeout.
        # Let the existing reader handle the reply, then stop the CLI channels.
        if self.ws is not None:
            app = self.ws.kernel_socket
            thread = self.ws.connection_thread
            socket = app.sock if app else None
            if socket and socket.connected and thread:
                try:
                    socket.send_close()
                except (OSError, WebSocketException):
                    pass  # The peer already went away.
                thread.join(timeout=1)
        self.remote.stop()
        self.remote = None


def wait_for_reply(transport, request, forward, tick, timeout=90):
    """Wait for a private silent execution without leaking its messages to Lab."""
    msg_id = request["header"]["msg_id"]
    transport.send("shell", request)
    reply, idle = None, False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        tick()
        for channel, message in transport.receive():
            if message["parent_header"].get("msg_id") != msg_id:
                forward(channel, message)
            elif channel == "shell" and message["msg_type"] == "execute_reply":
                reply = message["content"]
            elif channel == "iopub" and message["msg_type"] == "status":
                idle |= message["content"].get("execution_state") == "idle"
        if idle and reply is not None:
            return reply
        if not transport.connected:
            raise ColabError("Colab disconnected during workspace synchronization.")
        time.sleep(0.005)
    raise ColabError("Colab did not finish a workspace operation in time. Check the runtime before retrying.")
