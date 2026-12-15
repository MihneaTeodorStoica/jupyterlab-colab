"""Sign in to the official Colab CLI using Google's desktop OAuth client."""

import json
import shutil
import sys
import tempfile
from importlib.resources import files
from pathlib import Path

from colab_cli.auth import PUBLIC_SCOPES, InstalledAppFlow


def login(destination):
    client = json.loads(files("colab_cli").joinpath("oauth_config.json").read_text(encoding="utf-8"))
    flow = InstalledAppFlow.from_client_config(client, PUBLIC_SCOPES, autogenerate_code_verifier=True)
    desktop = shutil.which("xdg-open") is not None
    credentials = flow.run_local_server(
        host="127.0.0.1", port=0, timeout_seconds=300,
        open_browser=True, browser="xdg-open %s &" if desktop else None,
        authorization_prompt_message=None,
        success_message="Google returned to the local sign-in process. You can close this tab.",
        prompt="consent select_account",
    )
    if not credentials.refresh_token:
        raise ValueError("Google did not grant renewable access")
    data = json.loads(credentials.to_json())
    data["type"] = "authorized_user"
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".oauth-", mode="w", encoding="utf-8", delete=False) as out:
            temporary = Path(out.name)
            json.dump(data, out)
        temporary.replace(destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        login(Path(sys.argv[1]))
    except (Exception, KeyboardInterrupt) as exc:
        # OAuth exceptions may contain a callback URL or token response.
        sys.exit(f"Google sign-in did not complete ({type(exc).__name__}). Select Colab: Sign In to retry.")
    print("Google Colab sign-in saved for this user.")
