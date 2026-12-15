import errno
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from jupyterlab_colab.workspace import Workspace, WorkspaceError, _digest


def digest(data):
    return hashlib.sha256(data).hexdigest()


class MemoryRemote:
    def __init__(self):
        self.files = {}
        self.directories = set()
        self.seen = {}
        self.snapshots = []
        self.events = []
        self.before_upload = None
        self.after_upload = None
        self.before_download = None
        self.after_download = None
        self.download_bytes = None

    def snapshot(self, dirty=None):
        self.snapshots.append(dirty)
        for name in self.files:
            parent = name.rpartition("/")[0]
            while parent:
                self.directories.add(parent)
                parent = parent.rpartition("/")[0]
        if dirty is None:
            self.seen = {name: digest(data) for name, data in self.files.items()}
            self.seen.update(dict.fromkeys(self.directories, "dir"))
        else:
            for path in dirty:
                for name in self.files.keys() | self.directories | self.seen.keys():
                    if name == path or name.startswith(path + "/"):
                        if name in self.files:
                            self.seen[name] = digest(self.files[name])
                        elif name in self.directories:
                            self.seen[name] = "dir"
                        else:
                            self.seen.pop(name)
        return self.seen.copy()

    def _expect(self, relative):
        current = digest(self.files[relative]) if relative in self.files else None
        if relative in self.directories:
            current = "dir"
        if current != self.seen.get(relative):
            raise WorkspaceError(f"Colab file {relative!r} changed since its snapshot")

    def upload(self, local, relative, expected):
        self.events.append(("upload", relative))
        if self.before_upload is not None:
            self.before_upload(relative)
        contents = local.read()
        if digest(contents) != expected:
            raise WorkspaceError(f"Upload digest mismatch for {relative!r}")
        self._expect(relative)
        for name in self.files:
            if name.startswith(relative + "/") or relative.startswith(name + "/"):
                raise WorkspaceError(f"Remote file/directory collision at {relative!r}")
        self.files[relative] = contents
        self.seen[relative] = expected
        if self.after_upload is not None:
            self.after_upload(relative)

    def mkdir(self, relative):
        self._expect(relative)
        self.directories.add(relative)
        self.seen[relative] = "dir"

    def download(self, relative, local_temp, previous=None):
        self.events.append(("download", relative))
        self._expect(relative)
        if self.before_download is not None:
            self.before_download(local_temp, previous)
        contents = self.files[relative] if self.download_bytes is None else self.download_bytes
        local_temp.write_bytes(contents)
        if self.after_download is not None:
            self.after_download(relative)
        self._expect(relative)

    def delete(self, relative):
        self.events.append(("delete", relative))
        self._expect(relative)
        if relative in self.directories:
            if any(name.startswith(relative + "/") for name in self.files.keys() | self.directories):
                raise OSError(errno.ENOTEMPTY, "directory not empty")
            self.directories.remove(relative)
        else:
            del self.files[relative]
        del self.seen[relative]


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.root = self.base / "workspace"
        self.root.mkdir()
        self.state = self.base / "control" / "state.json"
        self.remote = MemoryRemote()
        self.workspace = Workspace(self.root, self.state, self.remote)

    def write(self, relative, data):
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def assert_state(self, files):
        state = json.loads(self.state.read_text(encoding="utf-8"))
        expected = {name: digest(data) for name, data in files.items()}
        for name in files:
            parent = name.rpartition("/")[0]
            while parent:
                expected[parent] = "dir"
                parent = parent.rpartition("/")[0]
        self.assertEqual(state, expected)

    def test_both_boundaries_reconcile_disjoint_changes_without_recopying(self):
        local = self.write("src/run.py", b"local first")
        self.remote.files["results/out.txt"] = b"remote first"
        self.workspace.push()
        result = self.root / "results/out.txt"
        self.assertEqual(result.read_bytes(), b"remote first")
        self.assertEqual(self.remote.files["src/run.py"], b"local first")
        self.assertCountEqual(self.remote.events, [("upload", "src/run.py"), ("download", "results/out.txt")])

        self.remote.events.clear()
        local.write_bytes(b"local second")
        self.remote.files["results/out.txt"] = b"remote second"
        self.workspace.pull()
        self.assertEqual(result.read_bytes(), b"remote second")
        self.assertEqual(self.remote.files["src/run.py"], b"local second")
        self.assertCountEqual(self.remote.events, [("upload", "src/run.py"), ("download", "results/out.txt")])
        self.assert_state(self.remote.files)

        self.remote.events.clear()
        with patch("jupyterlab_colab.workspace._digest", side_effect=AssertionError("unchanged files were rehashed")):
            self.workspace.push()
            self.workspace.pull()
        self.assertEqual(self.remote.events, [])

    def test_disjoint_deletes_survive_reattaching_to_same_runtime(self):
        local = self.write("local.txt", b"local")
        remote = self.write("remote.txt", b"remote")
        self.write("keep.txt", b"keep")
        self.workspace.push()
        local.unlink()
        del self.remote.files["remote.txt"]
        self.remote.events.clear()

        Workspace(self.root, self.state, self.remote).pull()
        self.assertFalse(remote.exists())
        self.assertEqual(self.remote.files, {"keep.txt": b"keep"})
        self.assertEqual(self.remote.events, [("delete", "local.txt")])
        self.assert_state(self.remote.files)

    def test_fresh_runtime_state_does_not_treat_missing_files_as_deletions(self):
        local = self.write("input.txt", b"input")
        self.workspace.push()
        replacement = MemoryRemote()
        Workspace(self.root, self.state.with_name("new-runtime.json"), replacement).push()
        self.assertEqual(local.read_bytes(), b"input")
        self.assertEqual(replacement.files, {"input.txt": b"input"})

    def test_conflict_detected_before_any_transfer_and_retries_after_resolution(self):
        local = self.write("z-conflict.txt", b"shared")
        self.workspace.push()
        self.write("a-unrelated.txt", b"new")
        local.write_bytes(b"local edit")
        self.remote.files[local.name] = b"remote edit"
        self.remote.events.clear()

        with self.assertRaisesRegex(WorkspaceError, "conflict.*z-conflict.txt"):
            Workspace(self.root, self.state, self.remote).pull()
        self.assertEqual(local.read_bytes(), b"local edit")
        self.assertEqual(self.remote.files[local.name], b"remote edit")
        self.assertEqual(self.remote.events, [])
        self.assert_state({local.name: b"shared"})

        local.write_bytes(b"remote edit")
        self.workspace.push()
        self.assertEqual(self.remote.events, [("upload", "a-unrelated.txt")])
        self.assert_state(self.remote.files)

    def test_delete_versus_edit_conflicts_in_both_directions(self):
        for delete_local in (True, False):
            with self.subTest(delete_local=delete_local):
                name = f"{delete_local}.txt"
                local = self.write(name, b"common")
                self.workspace.push()
                if delete_local:
                    local.unlink()
                    self.remote.files[name] = b"edited"
                else:
                    local.write_bytes(b"edited")
                    del self.remote.files[name]
                self.remote.events.clear()
                with self.assertRaisesRegex(WorkspaceError, "conflict"):
                    self.workspace.push()
                self.assertEqual(self.remote.events, [])
                if delete_local:
                    self.assertFalse(local.exists())
                    self.assertEqual(self.remote.files[name], b"edited")
                    local.write_bytes(b"edited")
                else:
                    self.assertEqual(local.read_bytes(), b"edited")
                    self.assertNotIn(name, self.remote.files)
                    self.remote.files[name] = b"edited"
                self.workspace.pull()

    def test_corrupt_download_preserves_destination_and_can_retry(self):
        local = self.write("nested/value.txt", b"first")
        self.workspace.push()
        self.remote.files["nested/value.txt"] = b"next version"
        self.remote.download_bytes = b"partial or corrupt"
        with self.assertRaisesRegex(WorkspaceError, "SHA-256"):
            self.workspace.pull()
        self.assertEqual(local.read_bytes(), b"first")
        self.assertEqual(list(local.parent.iterdir()), [local])
        self.assert_state({"nested/value.txt": b"first"})

        self.remote.download_bytes = None
        self.workspace.pull()
        self.assertEqual(local.read_bytes(), b"next version")
        self.assert_state(self.remote.files)

    def test_failed_later_transfer_checkpoints_successful_paths(self):
        local = self.write("a.txt", b"first")
        self.remote.files["z.txt"] = b"download"

        def fail(_):
            raise ConnectionError("provider token must not escape")

        self.remote.after_download = fail
        with self.assertRaisesRegex(WorkspaceError, "z.txt.*connection lost"):
            self.workspace.push()
        self.assertEqual(list(self.root.iterdir()), [local])
        self.assert_state({"a.txt": b"first"})

        # A later edit must merge from the checkpoint, not from an empty baseline.
        local.write_bytes(b"later local edit")
        self.remote.after_download = None
        self.remote.events.clear()
        Workspace(self.root, self.state, self.remote).pull()
        self.assertEqual(self.remote.files["a.txt"], b"later local edit")
        self.assertEqual((self.root / "z.txt").read_bytes(), b"download")
        self.assert_state(self.remote.files)

    def test_failed_state_replace_leaves_previous_state_and_retry_adopts_agreement(self):
        local = self.write("a.txt", b"old")
        self.workspace.push()
        local.write_bytes(b"new")
        with patch("jupyterlab_colab.workspace.os.replace", side_effect=OSError(errno.EIO, "state disk unavailable")):
            with self.assertRaisesRegex(WorkspaceError, "state disk unavailable"):
                self.workspace.push()
        self.assert_state({"a.txt": b"old"})
        self.assertEqual(list(self.state.parent.iterdir()), [self.state])
        self.assertEqual(self.remote.files["a.txt"], b"new")

        self.remote.events.clear()
        self.workspace.push()
        self.assertEqual(self.remote.events, [])
        self.assert_state({"a.txt": b"new"})

    def test_edit_during_download_does_not_replace_local_file(self):
        local = self.write("a.txt", b"old")
        self.workspace.push()
        self.remote.files["a.txt"] = b"remote update"
        self.remote.after_download = lambda _: local.write_bytes(b"uncommitted local edit")

        with self.assertRaisesRegex(WorkspaceError, "Local.*a.txt.*changed"):
            self.workspace.pull()
        self.assertEqual(local.read_bytes(), b"uncommitted local edit")
        self.assertEqual(self.remote.files["a.txt"], b"remote update")
        self.assert_state({"a.txt": b"old"})

    def test_download_does_not_clobber_a_file_created_after_last_check(self):
        self.remote.files["new.txt"] = b"remote data"
        local = self.root / "new.txt"
        link = os.link

        def create_local_first(*args, **kwargs):
            local.write_bytes(b"concurrent local creation")
            link(*args, **kwargs)

        with patch("jupyterlab_colab.workspace.os.link", side_effect=create_local_first):
            with self.assertRaisesRegex(WorkspaceError, "Local.*new.txt.*changed"):
                self.workspace.pull()
        self.assertEqual(local.read_bytes(), b"concurrent local creation")
        self.assertEqual(self.remote.files["new.txt"], b"remote data")
        self.assertEqual(list(self.root.iterdir()), [local])

    def test_upload_does_not_follow_a_replacement_symlink(self):
        outside = self.base / "outside.txt"
        outside.write_bytes(b"outside data")
        local = self.write("a.txt", b"workspace data")

        def replace_with_link(_):
            local.unlink()
            local.symlink_to(outside)

        self.remote.before_upload = replace_with_link
        with self.assertRaisesRegex(WorkspaceError, "Local.*a.txt.*changed"):
            self.workspace.push()
        self.assertTrue(local.is_symlink())
        self.assertEqual(outside.read_bytes(), b"outside data")
        self.assertEqual(self.remote.files, {"a.txt": b"workspace data"})

    def test_download_does_not_follow_parent_replaced_during_transfer(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "data").write_bytes(b"outside data")
        self.write("folder/data", b"prior version")
        self.workspace.push()
        self.remote.files["folder/data"] = b"download"

        def replace_parent(_):
            (self.root / "folder").rename(self.root / "moved")
            (self.root / "folder").symlink_to(outside, target_is_directory=True)

        self.remote.after_download = replace_parent
        with self.assertRaisesRegex(WorkspaceError, "Unsafe directory component.*folder"):
            self.workspace.pull()
        self.assertEqual((outside / "data").read_bytes(), b"outside data")
        moved = self.root / "moved/data"
        self.assertEqual(moved.read_bytes(), b"prior version")
        self.assertEqual(list(moved.parent.iterdir()), [moved])

    def test_remote_edit_during_upload_is_not_overwritten(self):
        local = self.write("a.txt", b"first")
        self.workspace.push()
        local.write_bytes(b"local edit")
        self.remote.before_upload = lambda name: self.remote.files.__setitem__(name, b"other remote edit")

        with self.assertRaisesRegex(WorkspaceError, "Colab.*a.txt.*changed"):
            self.workspace.push()
        self.assertEqual(local.read_bytes(), b"local edit")
        self.assertEqual(self.remote.files["a.txt"], b"other remote edit")
        self.assert_state({"a.txt": b"first"})

    def test_new_remote_file_during_transfer_is_reported_then_reconciled(self):
        self.write("a.txt", b"upload")
        self.remote.after_upload = lambda _: self.remote.files.__setitem__("new.txt", b"created mid-sync")

        with self.assertRaisesRegex(WorkspaceError, "Colab.*new.txt.*changed"):
            self.workspace.push()
        self.assert_state({"a.txt": b"upload"})
        self.remote.after_upload = None
        self.remote.events.clear()
        self.workspace.pull()
        self.assertEqual((self.root / "new.txt").read_bytes(), b"created mid-sync")
        self.assertEqual(self.remote.events, [("download", "new.txt")])

    def test_rejects_noncanonical_remote_paths_before_transfer(self):
        self.write("valid.txt", b"local")
        for relative in ("../outside", "/absolute", "dir/../outside", "dir//file", "./file", "dir\\file", "null\0file"):
            with self.subTest(relative=relative):
                self.remote.files = {relative: b"bad"}
                with self.assertRaisesRegex(WorkspaceError, "Unsafe workspace path"):
                    self.workspace.pull()
                self.assertEqual(self.remote.events, [])
        self.assertEqual(list(self.root.iterdir()), [self.root / "valid.txt"])

    def test_skips_hidden_files_and_notebooks(self):
        self.write("nested/.secret", b"private")
        self.write("nested/.config/data", b"private")
        self.write("nested/demo.ipynb", b"local notebook")
        self.write("notebook.ipynb/data", b"excluded directory")
        (self.root / ".link").symlink_to(self.base)
        self.remote.files.update({".hidden": b"remote", "nested/.hidden/data": b"remote", "nested/visible": b"plain"})

        self.workspace.push()
        self.assertEqual((self.root / "nested/visible").read_bytes(), b"plain")
        self.assertFalse((self.root / ".hidden").exists())
        self.assertFalse((self.root / "nested/.hidden").exists())
        self.assertEqual(self.remote.events, [("download", "nested/visible")])
        self.assert_state({"nested/visible": b"plain"})

    def test_rejects_remote_notebook_path_without_touching_local_notebook(self):
        local = self.write("nested/demo.ipynb", b"local notebook")
        self.remote.files["nested/demo.ipynb"] = b"remote notebook"
        with self.assertRaisesRegex(WorkspaceError, "notebook path.*demo.ipynb"):
            self.workspace.pull()
        self.assertEqual(local.read_bytes(), b"local notebook")
        self.assertEqual(self.remote.events, [])

    def test_rejects_visible_symlink_and_fifo_without_transfers(self):
        outside = self.base / "outside"
        outside.mkdir()
        for name, create in (("link", lambda path: path.symlink_to(outside)), ("pipe", os.mkfifo)):
            with self.subTest(name=name):
                path = self.root / name
                create(path)
                with self.assertRaisesRegex(WorkspaceError, f"Unsafe local entry.*{name}"):
                    self.workspace.push()
                self.assertEqual(self.remote.events, [])
                path.unlink()

    def test_rejects_symlink_in_root_and_state_parents(self):
        outside = self.base / "alias"
        outside.symlink_to(self.base, target_is_directory=True)
        for root, state in ((outside / self.root.name, self.state), (self.root, outside / "state.json")):
            with self.subTest(root=root, state=state):
                with self.assertRaisesRegex(WorkspaceError, "Unsafe directory component.*alias"):
                    Workspace(root, state, self.remote).push()
                self.assertEqual(self.remote.events, [])

    def test_file_directory_collision_preserves_both_sides(self):
        local = self.write("mixed", b"file")
        self.remote.files["mixed/child"] = b"child"
        with self.assertRaisesRegex(WorkspaceError, "file/directory collision.*mixed"):
            self.workspace.push()
        self.assertEqual(local.read_bytes(), b"file")
        self.assertEqual(self.remote.files, {"mixed/child": b"child"})
        self.assertEqual(self.remote.events, [])

        local.unlink()
        self.write("mixed/.secret", b"hidden")
        self.remote.directories.clear()
        self.remote.files = {"mixed": b"file"}
        with self.assertRaisesRegex(WorkspaceError, "local directory occupies"):
            self.workspace.pull()
        self.assertEqual((self.root / "mixed/.secret").read_bytes(), b"hidden")
        self.assertEqual(self.remote.events, [])

    def test_file_can_become_directory_after_synced_file_deletion(self):
        local = self.write("mixed", b"file")
        self.workspace.push()
        local.unlink()
        self.write("mixed/child", b"child")
        self.remote.events.clear()

        self.workspace.push()
        self.assertEqual(self.remote.files, {"mixed/child": b"child"})
        self.assertEqual(self.remote.events, [("delete", "mixed"), ("upload", "mixed/child")])
        self.assert_state(self.remote.files)

    def test_visible_state_file_is_not_transferred_or_overwritten_by_colab(self):
        local = self.write("input", b"data")
        self.state = self.root / "state.json"
        workspace = Workspace(self.root, self.state, self.remote)
        workspace.push()
        workspace.pull()
        self.assertEqual(self.remote.files, {local.name: b"data"})

        self.remote.files[self.state.name] = b"colliding remote data"
        with self.assertRaisesRegex(WorkspaceError, "collides with the local sync state file"):
            workspace.pull()
        self.assert_state({local.name: b"data"})

    def test_same_root_cannot_sync_concurrently_with_a_different_state_file(self):
        self.write("a.txt", b"upload")
        second_remote = MemoryRemote()
        second = Workspace(self.root, self.state.with_name("other.json"), second_remote)

        def try_other_workspace(_):
            with self.assertRaisesRegex(WorkspaceError, "Another sync"):
                second.push()

        self.remote.before_upload = try_other_workspace
        self.workspace.push()
        self.assertEqual(second_remote.events, [])
        second.push()
        self.assertEqual(second_remote.files, {"a.txt": b"upload"})


    def test_hot_path_with_one_thousand_files_hashes_only_the_edited_file(self):
        for index in range(1000):
            self.write(f"data/{index}", str(index).encode())
        self.workspace.sync(set())
        self.assertEqual(len(self.remote.files), 1000)
        self.remote.events.clear()
        self.remote.snapshots.clear()

        with patch("jupyterlab_colab.workspace._digest", wraps=_digest) as hashes, patch(
            "jupyterlab_colab.workspace.os.scandir", side_effect=AssertionError("unexpected full scan")
        ):
            self.workspace.sync(set())
            self.assertEqual(self.remote.snapshots, [])
            self.write("data/41", b"edited")
            self.workspace.sync({"data/41"})
            self.workspace.sync({"data/41"})
            self.workspace.sync(set())
            self.assertEqual(hashes.call_count, 1)
        self.assertTrue(all(paths == {"data/41"} for paths in self.remote.snapshots))
        self.assertEqual(self.remote.events, [("upload", "data/41")])
        self.assertEqual(self.remote.files["data/41"], b"edited")

    def test_watcher_stale_or_adapter_replaced_forces_full_reconciliation(self):
        local = self.write("data.txt", b"first")
        self.workspace.sync()
        local.write_bytes(b"missed local change")
        self.workspace.sync(None)
        self.assertEqual(self.remote.files[local.name], b"missed local change")
        replacement = MemoryRemote()
        replacement.files.update(self.remote.files, result=b"remote change")
        self.workspace.remote = replacement
        self.workspace.sync(set())
        self.assertIsNone(replacement.snapshots[0])
        self.assertEqual((self.root / "result").read_bytes(), b"remote change")

    def test_failed_incremental_transfer_rechecks_unannounced_changes_and_resumes(self):
        local = self.write("z", b"first")
        self.workspace.sync()
        self.write("a", b"saved")
        self.remote.files["z"] = b"next checkpoint"
        self.remote.download_bytes = b"next"

        def fail(_):
            raise OSError(errno.ENOSPC, "disk volume includes private data")

        self.remote.after_download = fail
        with self.assertRaisesRegex(WorkspaceError, "storage is full") as failure:
            self.workspace.sync({"a", "z"})
        self.assertNotIn("private data", str(failure.exception))
        self.assertEqual(local.read_bytes(), b"first")
        self.assert_state({"a": b"saved", "z": b"first"})
        self.write("a", b"new edit after error")
        self.remote.files["unreported"] = b"remote change"
        self.remote.download_bytes = None
        self.remote.after_download = None
        resumed = {}

        def check_resume(stage, previous):
            if previous is not None:
                resumed.update(partial=stage.read_bytes(), previous=previous.read())

        self.remote.before_download = check_resume
        self.workspace.sync(set())
        self.assertEqual(resumed, {"partial": b"next", "previous": b"first"})
        self.assertEqual(local.read_bytes(), b"next checkpoint")
        self.assertEqual(self.remote.files["a"], b"new edit after error")
        self.assertEqual((self.root / "unreported").read_bytes(), b"remote change")
        self.assert_state(self.remote.files)

    def test_incremental_directory_creation_rename_deletion_and_file_replacement(self):
        self.workspace.sync()
        self.write("old/nested/value", b"payload")
        (self.root / "old/empty").mkdir()
        self.workspace.sync({"old/nested/value", "old/empty"})
        self.assertEqual(self.remote.directories, {"old", "old/nested", "old/empty"})
        (self.root / "old").rename(self.root / "new")
        self.workspace.sync({"old", "new", "new/nested/value"})
        self.assertEqual(self.remote.directories, {"new", "new/nested", "new/empty"})
        self.assertEqual(self.remote.files, {"new/nested/value": b"payload"})
        self.remote.directories.remove("new/empty")
        self.remote.files["new/empty"] = b"replacement"
        self.workspace.sync({"new/empty"})
        self.assertEqual((self.root / "new/empty").read_bytes(), b"replacement")
        self.remote.files.clear()
        self.remote.directories.clear()
        self.remote.directories.add("empty")
        self.workspace.sync({"new", "empty"})
        self.assertFalse((self.root / "new").exists())
        self.assertTrue((self.root / "empty").is_dir())
        self.assertEqual(json.loads(self.state.read_text()), {"empty": "dir"})

    def test_child_event_after_directory_rename_rescans_before_propagating_removals(self):
        self.write("old/input", b"data")
        self.workspace.sync()
        (self.root / "old").rename(self.root / "renamed")
        self.workspace.sync({"old/input"})
        self.assertEqual(self.remote.files, {"renamed/input": b"data"})
        self.assertEqual(self.remote.directories, {"renamed"})

    def test_dirty_child_of_visible_state_path_cannot_upload_the_baseline(self):
        self.write("input", b"data")
        workspace = Workspace(self.root, self.root / "state.json", self.remote)
        workspace.sync()
        workspace.sync({"state.json/child"})
        self.assertEqual(self.remote.files, {"input": b"data"})

    def test_rejects_multiply_linked_files_even_after_warmup(self):
        local = self.write("visible", b"not shared")
        self.workspace.sync()
        os.link(local, self.base / "outside")
        local.write_bytes(b"private external data")
        with self.assertRaisesRegex(WorkspaceError, "Unsafe local entry"):
            self.workspace.sync({"visible"})
        self.assertEqual(self.remote.files["visible"], b"not shared")
        with self.assertRaisesRegex(WorkspaceError, "Unsafe local entry"):
            self.workspace.sync(set())

    def test_credential_files_never_cross_the_grant(self):
        names = [
            "credentials.json", "google-credentials.json", "application_default_credentials.json",
            "service-account-dev.json", "private.key", "key.pem", "cert.p12", "key.pfx", "id_rsa", "id_ed25519",
        ]
        for name in names:
            self.write("secrets/" + name, b"private local")
            self.remote.files[name] = b"private remote"
        self.workspace.sync()
        self.workspace.sync(set(names) | {"secrets/" + name for name in names})
        self.assertEqual(self.remote.events, [])
        self.assertTrue(all(not (self.root / name).exists() for name in names))
        self.assertEqual(json.loads(self.state.read_text()), {"secrets": "dir"})

    def test_swapped_workspace_root_does_not_propagate_deletions(self):
        self.write("input", b"shared")
        self.workspace.sync()
        self.root.rename(self.base / "unmounted")
        self.root.mkdir()
        with self.assertRaisesRegex(WorkspaceError, "Workspace root changed"):
            self.workspace.sync()
        self.assertEqual(self.remote.files["input"], b"shared")

    def test_root_swapped_during_download_does_not_change_the_detached_directory(self):
        self.write("value", b"first")
        self.workspace.sync()
        self.remote.files["value"] = b"changed"
        detached = self.base / "detached"

        def replace_root(_):
            self.root.rename(detached)
            self.root.mkdir()

        self.remote.after_download = replace_root
        with self.assertRaisesRegex(WorkspaceError, "Workspace root changed"):
            self.workspace.sync({"value"})
        self.assertEqual((detached / "value").read_bytes(), b"first")
        self.assertFalse((self.root / "value").exists())

    def test_private_stage_must_not_follow_links(self):
        outside = self.base / "outside"
        outside.mkdir(mode=0o700)
        self.state.parent.mkdir(mode=0o700)
        (self.state.parent / ".staging").symlink_to(outside, target_is_directory=True)
        self.remote.files["result"] = b"data"
        with self.assertRaisesRegex(WorkspaceError, "Unsafe directory"):
            self.workspace.sync()
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((self.root / "result").exists())

    def test_unsaved_editor_prevents_overwrite_and_ancestor_deletion(self):
        local = self.write("folder/script.py", b"saved")
        self.workspace.sync()
        self.workspace.protected = {"folder/script.py"}
        self.remote.files["folder/script.py"] = b"changed remotely"
        with self.assertRaisesRegex(WorkspaceError, "unsaved editor"):
            self.workspace.sync({"folder/script.py"})
        self.assertEqual(local.read_bytes(), b"saved")
        self.remote.files.clear()
        self.remote.directories.clear()
        with self.assertRaisesRegex(WorkspaceError, "unsaved editor"):
            self.workspace.sync({"folder"})
        self.assertEqual(local.read_bytes(), b"saved")
        self.workspace.protected.clear()
        self.workspace.sync(set())
        self.assertFalse(local.parent.exists())

    def test_resolution_revalidates_both_versions_and_editor_protection(self):
        local = self.write("doc.py", b"base")
        self.workspace.sync()
        local.write_bytes(b"edited")
        self.remote.files["doc.py"] = b"remote"
        with self.assertRaisesRegex(WorkspaceError, "conflict"):
            self.workspace.sync({"doc.py"})
        self.assertEqual(self.workspace.conflicts["doc.py"], {"local": digest(b"edited"), "remote": digest(b"remote")})
        self.workspace.protected.add("doc.py")
        with self.assertRaisesRegex(WorkspaceError, "unsaved editor"):
            self.workspace.resolve("doc.py", "remote")
        self.workspace.protected.clear()
        self.remote.files["doc.py"] = b"newer remote"
        with self.assertRaisesRegex(WorkspaceError, "changed"):
            self.workspace.resolve("doc.py", "local")
        self.assertEqual(local.read_bytes(), b"edited")
        self.assertEqual(self.remote.files["doc.py"], b"newer remote")
        with self.assertRaisesRegex(WorkspaceError, "conflict"):
            self.workspace.sync(set())
        local.write_bytes(b"another edit")
        with self.assertRaisesRegex(WorkspaceError, "changed"):
            self.workspace.resolve("doc.py", "remote")
        self.assertEqual(local.read_bytes(), b"another edit")

    def test_conflict_choices_preserve_displaced_bytes_and_other_decisions(self):
        for name in ("local", "remote", "both"):
            self.write(name, b"original")
        self.workspace.sync()
        for name in ("local", "remote", "both"):
            self.write(name, b"edited")
            self.remote.files[name] = b"other"
        with self.assertRaisesRegex(WorkspaceError, "conflict"):
            self.workspace.sync()
        self.assertEqual(set(self.workspace.conflicts), {"local", "remote", "both"})
        self.workspace.resolve("local", "local")
        self.assertEqual(set(self.workspace.conflicts), {"remote", "both"})
        self.workspace.resolve("remote", "remote")
        self.workspace.resolve("both", "both")
        self.assertEqual(self.workspace.conflicts, {})
        self.workspace.sync(set())
        sibling, = self.root.glob("both.remote-*")
        self.assertEqual(self.remote.files, {
            "local": b"edited", "remote": b"other", "both": b"edited", sibling.name: b"other"
        })
        for name, data in self.remote.files.items():
            self.assertEqual((self.root / name).read_bytes(), data)
        recovery = self.state.parent / ".recovery"
        self.assertEqual(recovery.stat().st_mode & 0o777, 0o700)
        copies = [path for path in recovery.rglob("*") if path.is_file()]
        self.assertEqual({path.name: path.read_bytes() for path in copies}, {
            "local": b"other", "remote": b"edited", "both": b"other"
        })
        self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in copies))
        self.assert_state(self.remote.files)

    def test_resolving_new_nested_conflicts_leaves_a_reattachable_baseline(self):
        for name in ("new/deep/a", "new/deep/b"):
            self.write(name, b"local")
            self.remote.files[name] = b"other"
        with self.assertRaisesRegex(WorkspaceError, "conflict"):
            self.workspace.sync()
        self.workspace.resolve("new/deep/a", "local")
        self.workspace.resolve("new/deep/b", "remote")
        Workspace(self.root, self.state, self.remote).sync()
        self.assertEqual(self.remote.files, {"new/deep/a": b"local", "new/deep/b": b"other"})
        self.assert_state(self.remote.files)

    def test_delete_edit_conflict_saves_displaced_bytes_before_deletion(self):
        local = self.write("entry", b"original")
        self.workspace.sync()
        local.write_bytes(b"edit")
        self.remote.files.clear()
        with self.assertRaisesRegex(WorkspaceError, "conflict"):
            self.workspace.sync()
        self.workspace.resolve("entry", "remote")
        self.assertFalse(local.exists())
        copy, = (self.state.parent / ".recovery").glob("*/local/entry")
        self.assertEqual(copy.read_bytes(), b"edit")

    def test_delete_of_directory_conflicts_with_added_remote_child(self):
        folder = self.root / "empty"
        folder.mkdir()
        self.workspace.sync()
        folder.rmdir()
        self.remote.files["empty/result"] = b"output"
        with self.assertRaisesRegex(WorkspaceError, "conflict"):
            self.workspace.sync({"empty"})
        self.assertEqual(set(self.workspace.conflicts), {"empty"})
        self.workspace.resolve("empty", "remote")
        self.assertEqual((folder / "result").read_bytes(), b"output")

    def test_conflict_edited_during_recovery_never_overwrites_newer_content(self):
        local = self.write("value", b"local")
        self.remote.files["value"] = b"remote"
        with self.assertRaisesRegex(WorkspaceError, "conflict"):
            self.workspace.sync()
        self.remote.after_download = lambda _: local.write_bytes(b"later local edit")
        with self.assertRaisesRegex(WorkspaceError, "changed during recovery"):
            self.workspace.resolve("value", "local")
        self.assertEqual(self.remote.files["value"], b"remote")
        self.assertEqual(local.read_bytes(), b"later local edit")

    def test_progress_reports_remaining_upload_bytes(self):
        self.write("first", b"123456")
        self.write("second", b"abc")
        remaining = []
        self.workspace.progress = lambda files, size: remaining.append((files, size))
        self.workspace.sync()
        self.assertEqual(remaining[0], (2, 9))
        self.assertIn((1, 3), remaining)
        self.assertEqual(remaining[-1], (0, 0))


if __name__ == "__main__":
    unittest.main()
