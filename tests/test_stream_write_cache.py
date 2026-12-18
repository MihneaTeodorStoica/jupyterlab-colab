import errno
import os
from pathlib import Path
import tempfile
import unittest

from jupyterlab_colab.stream_daemon import BLOCK, MAX, BlockCache, Project
from jupyterlab_colab.stream_host import ReadOnlyTree, WritableTree


class LocalClient:
    def __init__(self, tree):
        self.tree = tree
        self.requests = []

    def request(self, op, *args, payload=b''):
        self.requests.append((op, args, payload))
        return self.tree.request(op, list(args), payload)


class WriteCacheTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.file = self.root / 'data.bin'
        self.file.write_bytes(bytes(range(256)) * (MAX * 3 // 256))
        self.tree = WritableTree(self.root)
        self.client = LocalClient(self.tree)
        self.now = 0
        self.project = Project(self.client, writable=True, clock=lambda: self.now)

    def test_write_through_and_reader_invalidation(self):
        reader = self.project.open('/data.bin', os.O_RDONLY)
        writer = self.project.open('/data.bin', os.O_RDWR)
        self.assertEqual(self.project.read('/data.bin', 4, 0, reader), b'\x00\x01\x02\x03')
        self.assertEqual(self.project.write('/data.bin', b'WXYZ', 0, writer), 4)
        self.assertEqual(self.file.read_bytes()[:4], b'WXYZ')
        self.assertEqual(self.project.read('/data.bin', 4, 0, reader), b'WXYZ')
        self.project.truncate('/data.bin', 2, writer)
        self.assertEqual(self.file.read_bytes(), b'WX')
        self.assertEqual(self.project.read('/data.bin', 4, 0, reader), b'WX')

    def test_local_edit_detected_before_write_even_with_fresh_cache(self):
        handle = self.project.open('/data.bin', os.O_RDWR)
        self.project.read('/data.bin', 3, 0, handle)
        self.file.write_bytes(b'local edit')
        with self.assertRaises(OSError) as exc:
            self.project.write('/data.bin', b'bad', 0, handle)
        self.assertEqual(exc.exception.errno, errno.ESTALE)
        self.assertEqual(self.file.read_bytes(), b'local edit')

    def test_cache_hit_and_sequential_read_ahead(self):
        h = self.project.open('/data.bin', os.O_RDONLY)
        self.project.read('/data.bin', 32, 0, h)
        self.project.read('/data.bin', BLOCK - 32, 32, h)
        self.project.read('/data.bin', 4, BLOCK, h)
        self.project.read('/data.bin', 4, 2 * BLOCK, h)
        reads = [a for op, a, _ in self.client.requests if op == 'read']
        self.assertEqual(len(reads), 2)
        self.assertEqual(reads[0][2], BLOCK)
        self.assertEqual(reads[1][2], MAX)

    def test_cache_expiry_detects_external_edit(self):
        h = self.project.open('/data.bin', os.O_RDONLY)
        self.project.read('/data.bin', 3, 0, h)
        self.file.write_bytes(b'new')
        self.now = 1
        with self.assertRaises(OSError) as exc:
            self.project.read('/data.bin', 3, 0, h)
        self.assertEqual(exc.exception.errno, errno.ESTALE)
        h = self.project.open('/data.bin', os.O_RDONLY)
        self.assertEqual(self.project.read('/data.bin', 3, 0, h), b'new')

    def test_create_append_and_no_replace_rename(self):
        self.project.mkdir('/out', 0o700)
        h = self.project.create('/out/result', 0o600)
        self.project.write('/out/result', b'one', 0, h)
        self.project.release('/out/result', h)
        h = self.project.open('/out/result', os.O_WRONLY | os.O_APPEND)
        self.project.write('/out/result', b'two', 0, h)
        self.project.release('/out/result', h)
        self.assertEqual((self.root / 'out/result').read_bytes(), b'onetwo')
        with self.assertRaises(FileExistsError):
            self.project.rename('/out/result', '/data.bin')
        self.project.rename('/out/result', '/out/renamed')
        self.assertEqual((self.root / 'out/renamed').read_bytes(), b'onetwo')
        self.project.unlink('/out/renamed')
        self.project.rmdir('/out')
        self.assertFalse((self.root / 'out').exists())

    def test_protected_dirty_editor_and_unsafe_paths(self):
        h = self.project.open('/data.bin', os.O_RDWR)
        self.tree.protected = {'data.bin'}
        with self.assertRaises(OSError) as exc:
            self.project.write('/data.bin', b'x', 0, h)
        self.assertEqual(exc.exception.errno, errno.EBUSY)
        for path in ('/.env', '/credentials.json', '/../outside', '/demo.ipynb'):
            with self.subTest(path=path), self.assertRaises(OSError):
                self.project.create(path, 0o600)
        outside = self.root / 'outside'
        outside.write_bytes(b'outside')
        alias = self.root / 'alias'
        alias.symlink_to(outside)
        with self.assertRaises(OSError):
            self.project.open('/alias', os.O_RDWR)
        self.assertEqual(outside.read_bytes(), b'outside')

    def test_readonly_project_and_server_both_deny_writes(self):
        readonly = Project(LocalClient(ReadOnlyTree(self.root)), writable=False)
        with self.assertRaises(OSError) as exc:
            readonly.create('/new', 0o600)
        self.assertEqual(exc.exception.errno, errno.EROFS)
        with self.assertRaises(OSError):
            readonly.client.request('write', '/data.bin', 'fake', 0, False, payload=b'x')
        self.assertFalse((self.root / 'new').exists())

    def test_cache_lru_is_bounded(self):
        cache = BlockCache(6)
        cache.put(('a', 'v', 0), b'123')
        cache.put(('b', 'v', 0), b'456')
        cache.get(('a', 'v', 0))
        cache.put(('c', 'v', 0), b'789')
        self.assertIsNone(cache.get(('b', 'v', 0)))
        self.assertEqual(cache.size, 6)
        cache.invalidate('a')
        self.assertEqual(cache.size, 3)
