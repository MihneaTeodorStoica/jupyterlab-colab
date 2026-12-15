"""One private CLI state operation per process. Only this process changes CLI state."""

import json
import sys
from contextlib import redirect_stdout
from urllib.parse import urlsplit

from colab_cli.auth import AuthProvider
from colab_cli.client import Accelerator, COLAB_CLIENT_AGENT_HEADER, ColabRequestError, Shape
from colab_cli.common import state
from colab_cli.consumption import format_consumption_status

from .errors import UserError


_STALE = "This Colab session is missing or changed. Check Manage Runtimes before reconnecting."


def _proxy(session) -> dict:
    origin = urlsplit(session.url)
    token = session.token
    if (origin.scheme != "https" or not origin.hostname or origin.username is not None
            or not token or not token.isascii() or not token.isprintable()):
        raise UserError("Colab returned invalid runtime connection details. Reconnect from Manage Runtimes.")
    agent = COLAB_CLIENT_AGENT_HEADER
    return {
        "url": f"https://{origin.netloc}",
        "token": token,
        "headers": {agent["key"]: agent["value"], "X-Colab-Runtime-Proxy-Token": token},
    }


def perform(cli, action: str, name: str = "", endpoint: str = ""):
    if action == "usage":
        return format_consumption_status(cli.client.get_consumption_user_info())
    if action == "proxy":
        session = cli.get_session(name, ignore_missing_session=True)
        if session is None or session.endpoint != endpoint:
            raise UserError(_STALE)
        return _proxy(session)

    if action in ("prepare", "release"):
        # CLI commands otherwise contact the package and notices servers on startup.
        settings = cli.settings_store.load()
        if settings.enable_update_check:
            settings.enable_update_check = False
            cli.settings_store.save(settings)

    session = cli.store.get(name)
    if session is not None:
        if action in ("release", "verify") and session.endpoint != endpoint:
            raise UserError(_STALE)
        endpoint = session.endpoint
    assignments = cli.client.list_assignments()
    live = next((assignment for assignment in assignments if endpoint and assignment.endpoint == endpoint), None)
    if live is None:
        if session is not None and action == "prepare":
            raise UserError(_STALE)
        if session is not None and action in ("release", "verify"):
            cli.store.remove(name)
        return None
    if session is None and action == "release":
        # CLI stop also accepts raw endpoints. Never let it fall back to that mode.
        raise UserError(_STALE)
    return {
        "endpoint": live.endpoint,
        "hardware": "CPU" if live.accelerator == Accelerator.NONE else live.accelerator.value,
        "highRam": live.machine_shape == Shape.HIGH_RAM,
    }


def main():
    state.auth_provider = AuthProvider.ADC
    try:
        # CLI diagnostics are not part of the JSON protocol and can contain secrets.
        with redirect_stdout(sys.stderr):
            result = perform(state, *sys.argv[1:])
    except UserError as exc:
        reply = {"error": str(exc)}
    except SystemExit:
        reply = {"error": "Google credentials were rejected. Sign in again for this project."}
    except ColabRequestError as exc:
        status = exc.response.status_code
        if status == 401:
            message = "Google authorization expired. Sign in again for this project."
        elif status == 403:
            message = "Google denied Colab access. Check this account's permissions and Colab terms."
        elif status in (412, 429):
            message = "Colab reached an account or usage limit. Check active runtimes and try again later."
        else:
            message = "Colab could not complete this request. Check your account and try again later."
        reply = {"error": message}
    else:
        reply = {"value": result}
    print(json.dumps(reply))


if __name__ == "__main__":
    main()
