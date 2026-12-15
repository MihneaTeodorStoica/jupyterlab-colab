"""Exercise the local callback and ADC handoff without a live Google account."""

import contextlib
import io
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import google.auth
from colab_cli.auth import InstalledAppFlow

from jupyterlab_colab.login import login


class GoogleSignInTest(unittest.TestCase):
    def test_desktop_opener_completes_loopback_and_saves_private_adc(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            opener = root / "xdg-open"
            opener.write_text('#!/bin/sh\nexec "$TEST_PYTHON" -c \'import sys, urllib.request; urllib.request.urlopen(sys.argv[1], timeout=3).close()\' "$1"\n')
            opener.chmod(0o700)
            credentials = root / "google-credentials.json"
            run_local_server = InstalledAppFlow.run_local_server
            authorization_url = InstalledAppFlow.authorization_url

            def local_callback(flow, **kwargs):
                url, state = authorization_url(flow, **kwargs)
                self.assertIn("code_challenge", parse_qs(urlsplit(url).query))
                self.assertEqual(urlsplit(flow.redirect_uri).hostname, "127.0.0.1")
                return f"{flow.redirect_uri}?code=fixture&state={state}", state

            def token_exchange(flow, *, authorization_response, **kwargs):
                response = urlsplit(authorization_response)
                self.assertEqual(parse_qs(response.query)["code"], ["fixture"])
                flow.oauth2session.token = {
                    "access_token": "fixture", "refresh_token": "fixture-refresh",
                    "expires_at": time.time() + 3600,
                }

            def short_wait(flow, **kwargs):
                return run_local_server(flow, **(kwargs | {"timeout_seconds": 4}))

            with (
                patch.dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", TEST_PYTHON=sys.executable),
                patch.object(InstalledAppFlow, "authorization_url", local_callback),
                patch.object(InstalledAppFlow, "fetch_token", token_exchange),
                patch.object(InstalledAppFlow, "run_local_server", short_wait),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                login(credentials)

            self.assertEqual(credentials.stat().st_mode & 0o777, 0o600)
            loaded, _ = google.auth.load_credentials_from_file(str(credentials))
            self.assertEqual(loaded.refresh_token, "fixture-refresh")


if __name__ == "__main__":
    unittest.main()
