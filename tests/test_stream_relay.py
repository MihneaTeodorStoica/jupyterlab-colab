import asyncio
import errno
import json
import socket
import unittest

from jupyterlab_colab.stream_remote import Relay


class Comm:
    def __init__(self, relay):
        self.relay = relay
        self.requests = []
        self.buffers = []

    def send(self, data, buffers=()):
        self.requests.append(data)
        self.buffers.append(buffers)
        # Deliver a simulated local response through the actual callback.
        if data['op'] == 'read':
            result, buffers = {'id': data['id'], 'value': None}, [b'abc']
        else:
            result, buffers = {'id': data['id'], 'error': errno.EROFS}, []
        self.relay.receive({'content': {'data': result}, 'buffers': buffers})


class RelayTest(unittest.IsolatedAsyncioTestCase):
    async def test_range_response_and_error_cross_socket(self):
        relay = Relay('/unused', '', 'test')
        relay.comm = Comm(relay)
        a, b = socket.socketpair()
        reader, relay.writer = await asyncio.open_connection(sock=a)
        client, writer = await asyncio.open_connection(sock=b)
        pump = asyncio.create_task(relay.forward(reader))
        try:
            writer.write(b'{"op":"read","args":["/data",7,3],"size":0}\n')
            await writer.drain()
            reply = json.loads(await asyncio.wait_for(client.readline(), 1))
            self.assertEqual(reply['size'], 3)
            self.assertEqual(await asyncio.wait_for(client.readexactly(3), 1), b'abc')
            self.assertEqual(relay.comm.requests[0]['args'], ['/data', 7, 3])
            writer.write(b'{"op":"write","args":["/data",7],"size":3}\nxyz')
            await writer.drain()
            reply = json.loads(await asyncio.wait_for(client.readline(), 1))
            self.assertEqual(reply['error'], errno.EROFS)
            self.assertEqual(reply['size'], 0)
            self.assertEqual(relay.comm.buffers[1], [b'xyz'])
        finally:
            writer.close()
            await writer.wait_closed()
            await asyncio.wait_for(pump, 1)
            relay.writer.close()
            await relay.writer.wait_closed()
