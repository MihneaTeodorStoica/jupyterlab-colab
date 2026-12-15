import hashlib
import os
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch

from jupyterlab_colab.remote_fs import Mirror


class RemoteFileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / 'workspace'
        self.m = Mirror(self.root)
        self.addCleanup(self.m.close)

    def test_aliases_and_generation_replacement(self):
        secret = self.base / 'secret'
        secret.write_bytes(b'other')
        os.link(secret, self.root / 'linked')
        with self.assertRaises(ValueError):
            self.m.call('snapshot')
        (self.root / 'linked').unlink()
        (self.root / 'sub').symlink_to(self.base)
        with self.assertRaises(OSError):
            self.m.call('read', 'sub/secret', 0)
        (self.root / '.colab-generation').write_text(uuid.uuid4().hex)
        with self.assertRaisesRegex(ValueError, 'generation'):
            self.m.call('delete', 'sub/secret', 'dir')
        self.assertEqual(secret.read_bytes(), b'other')

    def test_failed_or_corrupt_stage_keeps_previous_checkpoint(self):
        current = self.root / 'checkpoint'
        current.write_bytes(b'previous')
        old = self.m.call('snapshot')['checkpoint']
        transfer = uuid.uuid4().hex
        with patch('os.write', side_effect=OSError(28, 'no space')):
            with self.assertRaises(OSError):
                self.m.call('append', transfer, 0, b'data')
        self.m.call('append', transfer, 0, b'corrupt')
        with self.assertRaises(ValueError):
            self.m.call('publish', transfer, 'checkpoint', old, hashlib.sha256(b'data').hexdigest())
        self.assertEqual(current.read_bytes(), b'previous')

    def test_no_full_rehash_on_clean_barrier_and_subtree_only(self):
        (self.root / 'folder').mkdir()
        (self.root / 'folder/kept').write_bytes(b'data')
        (self.root / 'edited').write_bytes(b'first')
        self.m.call('snapshot')
        self.m.call('barrier')
        with patch('os.listdir', side_effect=AssertionError('unexpected full scan')):
            self.assertEqual(self.m.call('barrier'), [])
            (self.root / 'edited').write_bytes(b'next')
            self.assertEqual(self.m.call('barrier'), ['edited'])
            self.assertEqual(self.m.call('snapshot', ['edited']), {'edited': hashlib.sha256(b'next').hexdigest()})
