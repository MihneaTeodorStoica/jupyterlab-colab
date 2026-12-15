"""Tests for the explicit, lazy Colab runtime opt-in."""

import unittest
from unittest.mock import Mock, patch

from jupyterlab_colab.transport import ColabError, Transport


class ProvisioningTest(unittest.TestCase):
    def test_existing_session_is_reused_without_provisioning(self):
        session = "jupyter-colab"

        with patch("colab_cli.common.state") as state:
            state.auth_provider = None
            state.get_session.return_value = type("Assignment", (), {
                "endpoint": "fixture",
                "url": "http://127.0.0.1",
                "token": "fixture",
                "kernel_id": "unrelated",
                "session_id": "unrelated",
            })()
            with patch("colab_cli.runtime.ColabRuntime") as runtime:
                # Stop after the existing-session lookup and record that no
                # allocator runs before the live WebSocket attachment boundary.
                runtime.side_effect = RuntimeError("fixture attach boundary")
                with self.assertRaisesRegex(ColabError, "RuntimeError"):
                    Transport(session, endpoint="fixture")
                state.get_session.assert_called_once_with(session, ignore_missing_session=True)
                runtime.assert_called_once_with("http://127.0.0.1", "fixture", kernel_id=None, session_id=None)
                state.store.add.assert_not_called()

    def test_replaced_assignment_is_rejected_before_kernel_creation(self):
        with patch("colab_cli.common.state") as state, patch("colab_cli.runtime.ColabRuntime") as runtime:
            state.get_session.return_value.endpoint = "replacement"
            with self.assertRaisesRegex(ColabError, "changed"):
                Transport("notebook", endpoint="original")
            runtime.assert_not_called()

    def test_cancelled_duplicate_only_closes_the_new_channel(self):
        from jupyterlab_colab.kernel import attachment

        peer = Mock()
        peer.request.side_effect = [
            {"name": "notebook", "endpoint": "fixture", "ids": {}},
            ColabError("Second VM cancelled"),
        ]
        with patch("colab_cli.common.state") as state, patch("colab_cli.runtime.ColabRuntime") as runtime:
            state.get_session.return_value.endpoint = "fixture"
            remote = runtime.return_value
            remote.kernel_client.id = "another-notebooks-kernel"
            with self.assertRaisesRegex(ColabError, "cancelled"):
                with attachment(peer):
                    self.fail("An unapproved kernel must never accept code")
            remote.stop.assert_called_once_with()
            remote.kernel_client._manager.shutdown_kernel.assert_not_called()

    def test_missing_session_cannot_allocate_in_bridge(self):
        with patch("colab_cli.common.state") as state:
            state.get_session.return_value = None
            with self.assertRaisesRegex(ColabError, "No live"):
                Transport("missing", endpoint="fixture")
            state.client.assign.assert_not_called()


if __name__ == "__main__":
    unittest.main()
