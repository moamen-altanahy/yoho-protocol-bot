import asyncio
import contextlib
import pathlib
import socket
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import capture_common as cc  # noqa: E402
import capture_proxy  # noqa: E402
import mock_server  # noqa: E402
from yoho.bot import Bot  # noqa: E402
from yoho.config import Config  # noqa: E402
from yoho.frames import FrameCodec, decode_json  # noqa: E402
from yoho.transport import FrameConnection  # noqa: E402

MAGIC, VERSION = b"YH", 1


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class ProxyTests(unittest.TestCase):
    def test_a_session_relayed_through_the_proxy_is_written_to_the_recording(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                out = pathlib.Path(tmp) / "capture.jsonl"
                mock = mock_server.MockServer("127.0.0.1", 0, room_count=5)
                backend = await asyncio.start_server(mock.handle, "127.0.0.1", 0)
                backend_port = backend.sockets[0].getsockname()[1]
                listen_port = free_port()

                args = capture_proxy.build_parser().parse_args([
                    "--listen", f"127.0.0.1:{listen_port}",
                    "--target", f"127.0.0.1:{backend_port}",
                    "--out", str(out), "--quiet",
                ])
                proxy = capture_proxy.CaptureProxy(args)
                task = asyncio.create_task(proxy.run())
                await asyncio.sleep(0.3)
                try:
                    codec = FrameCodec(MAGIC, VERSION)
                    conn = FrameConnection(codec, "127.0.0.1", listen_port, connect_timeout=3)
                    await conn.open()
                    await conn.send(16, 1, b'{"deviceId":"d-1"}')
                    frame = await conn.recv(timeout=3)
                    await conn.close()
                finally:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                    proxy.sink.close()
                    backend.close()
                    await backend.wait_closed()

                records = cc.load_records(out)
                return frame, records

        frame, records = asyncio.run(scenario())
        self.assertEqual(frame.opcode, 17)
        self.assertEqual(decode_json(frame.payload)["server"], "mock-yoho")
        self.assertEqual([(r["dir"], r["opcode"]) for r in records], [("c2s", 16), ("s2c", 17)])


class BotSessionTests(unittest.TestCase):
    def test_the_bot_reconnects_after_the_server_drops_the_connection(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                mock = mock_server.MockServer("127.0.0.1", 0, room_count=8, drop_every=4)
                backend = await asyncio.start_server(mock.handle, "127.0.0.1", 0)
                port = backend.sockets[0].getsockname()[1]

                cfg = Config()
                cfg.endpoint.host = "127.0.0.1"
                cfg.endpoint.port = port
                cfg.endpoint.connect_timeout = 3
                cfg.auth.device_id = "d-1"
                cfg.auth.token = "t-1"
                cfg.auth.app_version = "1.0"
                cfg.request_timeout_seconds = 3
                cfg.scan.interval_seconds = 0.2
                cfg.scan.min_users = 0
                cfg.scan.pages = 1
                cfg.scan.max_candidates = 4
                cfg.join.dwell_seconds = 0
                cfg.join.join_attempts = 1
                cfg.heartbeat.interval_seconds = 0.2
                cfg.heartbeat.timeout_seconds = 0.2
                cfg.heartbeat.max_missed = 1
                cfg.reconnect.base_delay = 0.1
                cfg.reconnect.max_delay = 0.2
                cfg.reconnect.factor = 1.0
                cfg.reconnect.jitter = 0.0
                cfg.state_file = str(pathlib.Path(tmp) / "state.json")

                bot = Bot(cfg)
                stop = asyncio.Event()

                async def stopper():
                    await asyncio.sleep(2.0)
                    stop.set()

                with self.assertLogs("yoho.bot", level="INFO") as logs:
                    await asyncio.gather(bot.run(stop), stopper())

                backend.close()
                await backend.wait_closed()
                return "\n".join(logs.output)

        text = asyncio.run(scenario())
        self.assertGreaterEqual(text.count("connecting"), 2, text)
        self.assertIn("session failed, reconnecting", text)
        self.assertIn("handshake ok", text)
        self.assertIn("login ok", text)

    def test_a_server_that_never_answers_is_retried_with_backoff(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                port = free_port()  # nothing is listening there
                cfg = Config()
                cfg.endpoint.host = "127.0.0.1"
                cfg.endpoint.port = port
                cfg.endpoint.connect_timeout = 0.2
                cfg.reconnect.base_delay = 0.1
                cfg.reconnect.max_delay = 0.2
                cfg.reconnect.factor = 1.0
                cfg.reconnect.jitter = 0.0
                cfg.reconnect.max_attempts = 2
                cfg.state_file = str(pathlib.Path(tmp) / "state.json")

                stop = asyncio.Event()
                with self.assertLogs("yoho.bot", level="INFO") as logs:
                    await Bot(cfg).run(stop)
                return "\n".join(logs.output)

        text = asyncio.run(scenario())
        self.assertIn("giving up after max attempts", text)
        self.assertEqual(text.count("session failed, reconnecting"), 2)


if __name__ == "__main__":
    unittest.main()
