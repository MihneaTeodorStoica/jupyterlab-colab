import errno
import os
from pathlib import Path
import tempfile
import unittest

from jupyterlab_colab.stream_host import ReadOnlyTree


class StreamingTreeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'project'
        self.root.mkdir()
        (self.root / 'data.bin').write_bytes(b'0123456789')
        (self.root / 'folder').mkdir()
        (self.root / 'folder' / 'module.py').write_text('x = 1')
        self.tree = ReadOnlyTree(self.root)

    def test_metadata_and_range_reads_only(self):
        value, data = self.tree.request('stat', ['/data.bin'])
        self.assertEqual(value['st_size'], 10)
        self.assertEqual(data, b'')
        self.assertEqual(self.tree.request('read', ['/data.bin', 3, 4]), (None, b'3456'))
        self.assertEqual(self.tree.request('read', ['/data.bin', 9, 4]), (None, b'9'))
        self.assertEqual(self.tree.request('read', ['/data.bin', 10, 4]), (None, b''))
        self.assertEqual(self.tree.request('list', ['/folder'])[0], ['module.py'])

    def test_rejects_traversal_and_exclusions(self):
        for name in ['/.env', '/credentials.json', '/a.ipynb', '/folder/.git/config',
                     '/../outside', '/folder/../data.bin', '//data.bin', 'data.bin', '/a\\b']:
            with self.subTest(name=name), self.assertRaises(OSError):
                self.tree.request('stat', [name])
        (self.root / '.env').write_text('private')
        (self.root / 'x.ipynb').write_text('private')
        (self.root / 'credentials.json').write_text('private')
        self.assertEqual(self.tree.request('list', ['/'])[0], ['data.bin', 'folder'])

    def test_links_and_special_files_are_not_exported(self):
        outside = self.root.parent / 'outside'
        outside.write_text('secret')
        (self.root / 'alias').symlink_to(outside)
        (self.root / 'diralias').symlink_to(self.root.parent, target_is_directory=True)
        os.link(outside, self.root / 'hardlink')
        os.mkfifo(self.root / 'fifo')
        for name in ('alias', 'hardlink', 'fifo', 'diralias/outside'):
            with self.subTest(name=name), self.assertRaises(OSError):
                self.tree.request('read', ['/' + name, 0, 10])
        self.assertEqual(self.tree.request('list', ['/'])[0], ['data.bin', 'folder'])

    def test_rejects_write_and_invalid_offsets(self):
        for op, args in [('write', ['/data.bin', 0, 1]), ('read', ['/data.bin', -1, 1]),
                         ('read', ['/data.bin', 0, 1024**2 + 1]), ('read', ['/data.bin', True, 1])]:
            with self.subTest(op=op, args=args), self.assertRaises(OSError):
                self.tree.request(op, args)
        self.assertEqual((self.root / 'data.bin').read_bytes(), b'0123456789')

    def test_replaced_project_root_is_rejected(self):
        self.root.rename(self.root.with_name('old'))
        self.root.mkdir()
        (self.root / 'data.bin').write_text('replacement')
        with self.assertRaises(OSError) as exc:
            self.tree.request('read', ['/data.bin', 0, 10])
        self.assertEqual(exc.exception.errno, errno.ESTALE)
