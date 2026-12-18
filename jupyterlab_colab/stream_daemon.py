"""Remote FUSE process; bootstrapped from source, no local credentials."""

import errno
import json
import os
import socket
import sys

from mfusepy import FUSE, Operations, FuseOSError

MAX = 1024 * 1024
HEADER = 512 * 1024


class ReadOnly(Operations):
    def __init__(self, sock):
        self.sock = sock
        self.reader = sock.makefile('rb')

    def request(self, op, *args):
        try:
            self.sock.sendall(json.dumps(dict(op=op, args=args)).encode() + b'\n')
            raw = self.reader.readline(HEADER + 1)
            if not raw or len(raw) > HEADER:
                raise ValueError('Missing reply')
            reply = json.loads(raw)
            if reply.get('error'):
                raise FuseOSError(reply['error'])
            size = reply['size']
            if type(size) is not int or not 0 <= size <= MAX:
                raise ValueError('Invalid reply')
            payload = self.reader.read(size)
            if len(payload) != size:
                raise ValueError('Truncated reply')
            return reply['value'], payload
        except FuseOSError:
            raise
        except (OSError, ValueError, KeyError, TypeError):
            raise FuseOSError(errno.EIO) from None

    def getattr(self, path, fh=None):
        return self.request('stat', path)[0]

    def readdir(self, path, fh):
        return ['.', '..', *self.request('list', path)[0]]

    def open(self, path, flags):
        if flags & (os.O_ACCMODE | os.O_TRUNC | os.O_CREAT):
            raise FuseOSError(errno.EROFS)
        self.getattr(path)
        return 0

    def read(self, path, size, offset, fh):
        # FUSE may request more than the protocol cap.
        data = bytearray()
        while len(data) < size:
            count = min(MAX, size - len(data))
            chunk = self.request('read', path, offset + len(data), count)[1]
            data.extend(chunk)
            if len(chunk) < count:
                break
        return bytes(data)

    def access(self, path, mode):
        if mode & os.W_OK:
            raise FuseOSError(errno.EROFS)
        self.getattr(path)
        return 0

    def write(self, *args):
        raise FuseOSError(errno.EROFS)

    create = unlink = rename = mkdir = rmdir = truncate = chmod = chown = utimens = symlink = link = write


if __name__ == '__main__':
    sock = socket.socket(fileno=int(sys.argv[1]))
    sock.settimeout(30)
    FUSE(ReadOnly(sock), sys.argv[2], foreground=True, nothreads=True, ro=True,
         direct_io=True, attr_timeout=0, entry_timeout=0, negative_timeout=0)
