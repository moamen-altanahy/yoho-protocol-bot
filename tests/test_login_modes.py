import asyncio
import contextlib
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import mock_server  # noqa: E402
from yoho.adapter import DirectAdapter, ProtocolMap  # noqa: E402
from yoho.config import Config  # noqa: E402
from yoho.errors import AuthFailed, BoxDenied  # noqa: E402


def make_config(port, **auth):
    cfg = Config()
    cfg.endpoint.host = "127.0.0.1"
    cfg.endpoint.port = port
    cfg.endpoint.connect_timeout = 3
    cfg.request_timeout_seconds = 3
    cfg.auth.app_version = "1.0"
    for key, value in auth.items():
        setattr(cfg.auth, key, value)
    return cfg


async def with_server(scenario):
    """Run ``scenario(port)`` against the bundled server on a free port."""
    mock = mock_server.MockServer("127.0.0.1", 0, room_count=5)
    server = await asyncio.start_server(mock.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        return await scenario(port)
    finally:
        server.close()
        await server.wait_closed()


async def connect(cfg):
    adapter = DirectAdapter(cfg, ProtocolMap.load(ROOT / "protocol_map.json"))
    await adapter.open()
    await adapter.handshake()
    return adapter


class LoginModeTests(unittest.TestCase):
    def test_password_login_uses_the_account_and_caches_the_token(self):
        async def scenario(port):
            cfg = make_config(port, mode="password", account="0100", password="secret", token="")
            adapter = await connect(cfg)
            try:
                body = await adapter.login()
            finally:
                await adapter.close()
            return cfg, adapter, body

        cfg, adapter, body = asyncio.run(with_server(scenario))
        self.assertEqual(adapter.auth_mode, "password")
        self.assertEqual(adapter.user_id, "u-0100")
        self.assertTrue(adapter.session_token.startswith("sess-0100"))
        self.assertEqual(cfg.auth.token, adapter.session_token)
        self.assertEqual(body["code"], 0)

    def test_a_wrong_password_is_an_auth_failure(self):
        async def scenario(port):
            cfg = make_config(port, mode="password", account="0100", password="wrong")
            adapter = await connect(cfg)
            try:
                with self.assertRaises(AuthFailed):
                    await adapter.login()
            finally:
                await adapter.close()

        asyncio.run(with_server(scenario))

    def test_password_mode_without_credentials_fails_before_any_request(self):
        cfg = make_config(1, mode="password", account="", password="")
        adapter = DirectAdapter(cfg, ProtocolMap.load(ROOT / "protocol_map.json"))
        with self.assertRaises(AuthFailed):
            asyncio.run(adapter.login())

    def test_a_rejected_token_falls_back_to_the_credentials(self):
        async def scenario(port):
            cfg = make_config(port, mode="token", token="expired", account="0100", password="secret")
            adapter = await connect(cfg)
            try:
                await adapter.login()
            finally:
                await adapter.close()
            return adapter

        adapter = asyncio.run(with_server(scenario))
        self.assertEqual(adapter.auth_mode, "password")
        self.assertTrue(adapter.session_token.startswith("sess-0100"))

    def test_auto_mode_starts_from_the_token_when_one_is_set(self):
        async def scenario(port):
            cfg = make_config(port, mode="auto", token="t-1", account="0100", password="secret")
            adapter = await connect(cfg)
            try:
                await adapter.login()
            finally:
                await adapter.close()
            return adapter

        adapter = asyncio.run(with_server(scenario))
        self.assertEqual(adapter.auth_mode, "token")

    def test_auto_mode_falls_to_the_credentials_when_the_token_is_empty(self):
        async def scenario(port):
            cfg = make_config(port, mode="auto", token="", account="0100", password="secret")
            adapter = await connect(cfg)
            try:
                await adapter.login()
            finally:
                await adapter.close()
            return adapter

        adapter = asyncio.run(with_server(scenario))
        self.assertEqual(adapter.auth_mode, "password")

    def test_a_device_id_is_generated_when_the_config_has_none(self):
        cfg = make_config(1, mode="password", account="0100", password="secret", device_id="")
        adapter = DirectAdapter(cfg, ProtocolMap.load(ROOT / "protocol_map.json"))
        self.assertTrue(adapter.device_id.startswith("yoho-"))
        self.assertGreater(len(adapter.device_id), 10)

    def test_a_configured_device_id_is_kept(self):
        cfg = make_config(1, device_id="d-fixed")
        adapter = DirectAdapter(cfg, ProtocolMap.load(ROOT / "protocol_map.json"))
        self.assertEqual(adapter.device_id, "d-fixed")


class BoxCallTests(unittest.TestCase):
    def test_the_box_list_and_an_open_come_back_over_the_socket(self):
        async def scenario(port):
            cfg = make_config(port, mode="password", account="0100", password="secret")
            adapter = await connect(cfg)
            try:
                await adapter.login()
                boxes = await adapter.list_boxes(1, 50)
                opened = await adapter.open_box(boxes[0]["boxId"], count=1)
                return boxes, opened
            finally:
                await adapter.close()

        boxes, opened = asyncio.run(with_server(scenario))
        self.assertEqual(len(boxes), 3)
        self.assertEqual(opened["code"], 0)
        self.assertTrue(opened["rewards"])

    def test_an_empty_box_is_refused_with_its_code(self):
        async def scenario(port):
            cfg = make_config(port, mode="password", account="0100", password="secret")
            adapter = await connect(cfg)
            try:
                await adapter.login()
                boxes = {box["boxId"]: box for box in await adapter.list_boxes(1, 50)}
                empty = next(box_id for box_id, box in boxes.items() if box["count"] == 0)
                with self.assertRaises(BoxDenied) as caught:
                    await adapter.open_box(empty)
                return caught.exception
            finally:
                await adapter.close()

        exc = asyncio.run(with_server(scenario))
        self.assertEqual(exc.code, 1002)

    def test_an_unknown_box_is_refused_with_its_code(self):
        async def scenario(port):
            cfg = make_config(port, mode="password", account="0100", password="secret")
            adapter = await connect(cfg)
            try:
                await adapter.login()
                with self.assertRaises(BoxDenied) as caught:
                    await adapter.open_box("nope")
                return caught.exception
            finally:
                await adapter.close()

        exc = asyncio.run(with_server(scenario))
        self.assertEqual(exc.code, 1003)


if __name__ == "__main__":
    unittest.main()
