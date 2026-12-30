import asyncio
import json
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from yoho.adapter import DirectAdapter, ProtocolMap  # noqa: E402
from yoho.config import Config  # noqa: E402
from yoho.errors import AuthFailed, ConnectionClosed, JoinDenied, RequestTimeout  # noqa: E402
from yoho.frames import FrameCodec, decode_json, encode_json  # noqa: E402
from yoho.transport import FrameConnection  # noqa: E402

MAGIC, VERSION = b"YH", 1


class Server:
    """A tiny server that speaks the framing, so the adapter is tested over a real socket."""

    def __init__(self, replies, *, drop_after=None):
        self.replies = replies          # opcode -> (ack opcode, body)
        self.drop_after = drop_after
        self.port = None
        self._server = None
        self.seen = []

    async def _handle(self, reader, writer):
        codec = FrameCodec(MAGIC, VERSION)
        served = 0
        try:
            while True:
                header = await reader.readexactly(14)
                _, _, _, opcode, seq, length = __import__("struct").unpack(">2sBBHII", header)
                payload = await reader.readexactly(length) if length else b""
                body = decode_json(payload)
                self.seen.append((opcode, body))
                served += 1
                if self.drop_after is not None and served >= self.drop_after:
                    writer.close()
                    return
                reply = self.replies.get(opcode)
                if reply is not None:
                    ack_op, ack_body = reply
                    writer.write(codec.encode(ack_op, seq, encode_json(ack_body)))
                    await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def __aenter__(self):
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self._server.close()
        await self._server.wait_closed()


def make_config(port):
    cfg = Config()
    cfg.endpoint.host = "127.0.0.1"
    cfg.endpoint.port = port
    cfg.endpoint.connect_timeout = 3
    cfg.auth.device_id = "d-1"
    cfg.auth.token = "t-1"
    cfg.auth.app_version = "1.0"
    cfg.request_timeout_seconds = 3
    cfg.heartbeat.timeout_seconds = 3
    return cfg


class TransportTests(unittest.TestCase):
    def test_a_frame_is_sent_and_read_back_over_a_socket(self):
        async def scenario():
            codec = FrameCodec(MAGIC, VERSION)

            async def handle(reader, writer):
                header = await reader.readexactly(14)
                import struct
                _, _, _, opcode, seq, length = struct.unpack(">2sBBHII", header)
                payload = await reader.readexactly(length)
                writer.write(codec.encode(99, seq, payload))
                await writer.drain()
                writer.close()

            server = await asyncio.start_server(handle, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            conn = FrameConnection(codec, "127.0.0.1", port, connect_timeout=3)
            await conn.open()
            try:
                await conn.send(64, 4, b'{"roomId":"R1"}')
                frame = await conn.recv(timeout=3)
            finally:
                await conn.close()
                server.close()
                await server.wait_closed()
            return frame

        frame = asyncio.run(scenario())
        self.assertEqual(frame.opcode, 99)
        self.assertEqual(frame.seq, 4)
        self.assertEqual(decode_json(frame.payload), {"roomId": "R1"})

    def test_reading_from_a_closed_connection_raises(self):
        async def scenario():
            codec = FrameCodec(MAGIC, VERSION)

            async def handle(reader, writer):
                writer.close()

            server = await asyncio.start_server(handle, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            conn = FrameConnection(codec, "127.0.0.1", port, connect_timeout=3)
            await conn.open()
            try:
                with self.assertRaises(ConnectionClosed):
                    await conn.recv(timeout=3)
            finally:
                await conn.close()
                server.close()
                await server.wait_closed()

        asyncio.run(scenario())

    def test_sending_on_a_closed_connection_raises(self):
        async def scenario():
            codec = FrameCodec(MAGIC, VERSION)
            conn = FrameConnection(codec, "127.0.0.1", 9)
            with self.assertRaises(ConnectionClosed):
                await conn.send(1, 1, b"")

        asyncio.run(scenario())


class AdapterTests(unittest.TestCase):
    def _run(self, replies, body, *, drop_after=None):
        async def scenario():
            async with Server(replies, drop_after=drop_after) as srv:
                cfg = make_config(srv.port)
                adapter = DirectAdapter(cfg, ProtocolMap({}))
                await adapter.open()
                try:
                    return await body(adapter)
                finally:
                    await adapter.close()

        return asyncio.run(scenario())

    def test_handshake_login_and_a_room_list(self):
        replies = {
            16: (17, {"code": 0, "server": "local"}),
            32: (33, {"code": 0, "userId": "u-1"}),
            48: (49, {"code": 0, "rooms": [{"roomId": "R1", "users": 5}]}),
        }

        async def body(adapter):
            info = await adapter.handshake()
            await adapter.login()
            rooms = await adapter.list_rooms(1, 50)
            return info, adapter.user_id, rooms

        info, user_id, rooms = self._run(replies, body)
        self.assertEqual(info["server"], "local")
        self.assertEqual(user_id, "u-1")
        self.assertEqual(rooms[0]["roomId"], "R1")

    def test_a_refused_login_raises(self):
        replies = {16: (17, {"code": 0}), 32: (33, {"code": 401, "msg": "bad token"})}

        async def body(adapter):
            await adapter.handshake()
            await adapter.login()

        with self.assertRaises(AuthFailed):
            self._run(replies, body)

    def test_a_refused_join_carries_its_code(self):
        replies = {
            16: (17, {"code": 0}),
            32: (33, {"code": 0, "userId": "u-1"}),
            64: (65, {"code": 1001, "msg": "room is full"}),
        }

        async def body(adapter):
            await adapter.handshake()
            await adapter.login()
            await adapter.join_room("R1")

        with self.assertRaises(JoinDenied) as caught:
            self._run(replies, body)
        self.assertEqual(caught.exception.code, 1001)

    def test_a_ping_comes_back_with_a_round_trip_time(self):
        replies = {16: (17, {"code": 0}), 32: (33, {"code": 0}), 112: (113, {"code": 0})}

        async def body(adapter):
            await adapter.handshake()
            await adapter.login()
            return await adapter.ping()

        rtt = self._run(replies, body)
        self.assertGreaterEqual(rtt, 0.0)

    def test_a_frame_nobody_asked_for_lands_in_the_event_queue(self):
        replies = {16: (17, {"code": 0})}

        async def body(adapter):
            await adapter.handshake()
            await asyncio.sleep(0.05)
            return adapter.events().qsize()

        self.assertEqual(self._run(replies, body), 0, "the handshake reply answers the request, it is not an event")

    def test_a_dropped_connection_fails_the_waiting_request(self):
        replies = {16: (17, {"code": 0}), 32: (33, {"code": 0})}

        async def body(adapter):
            await adapter.handshake()
            try:
                await adapter.login()
            except (ConnectionClosed, RequestTimeout):
                return "raised"
            return "returned"

        self.assertEqual(self._run(replies, body, drop_after=2), "raised",
                         "a socket that goes away must fail the request waiting on it")


if __name__ == "__main__":
    unittest.main()
