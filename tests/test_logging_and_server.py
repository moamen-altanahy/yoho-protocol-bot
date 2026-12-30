import io
import json
import logging
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from yoho.config import LogConfig  # noqa: E402
from yoho.logging_setup import log_ev, setup_logging  # noqa: E402
import mock_server  # noqa: E402


class LoggingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.logfile = pathlib.Path(self.tmp.name) / "logs" / "bot.log"
        self.root = logging.getLogger()
        self.saved_handlers = list(self.root.handlers)
        self.saved_level = self.root.level

    def tearDown(self):
        for handler in list(self.root.handlers):
            handler.close()
            self.root.removeHandler(handler)
        for handler in self.saved_handlers:
            self.root.addHandler(handler)
        self.root.setLevel(self.saved_level)
        self.tmp.cleanup()

    def test_a_text_line_carries_the_event_and_its_fields(self):
        setup_logging(LogConfig(level="INFO", file=str(self.logfile), json=False))
        log_ev(logging.getLogger("yoho.test"), "info", "joined room", room_id="R1", users=42)

        line = self.logfile.read_text(encoding="utf-8").strip().splitlines()[-1]

        self.assertIn("joined room", line)
        self.assertIn("room_id=R1", line)
        self.assertIn("users=42", line)
        self.assertIn("INFO", line)

    def test_a_json_line_is_one_object_per_event(self):
        setup_logging(LogConfig(level="DEBUG", file=str(self.logfile), json=True))
        log_ev(logging.getLogger("yoho.test"), "warning", "session failed", attempt=2, delay=1.5)

        record = json.loads(self.logfile.read_text(encoding="utf-8").strip().splitlines()[-1])

        self.assertEqual(record["msg"], "session failed")
        self.assertEqual(record["level"], "WARNING")
        self.assertEqual(record["attempt"], 2)
        self.assertEqual(record["delay"], 1.5)
        self.assertIn("ts", record)

    def test_the_file_rotates_at_the_size_it_is_given(self):
        cfg = LogConfig(level="INFO", file=str(self.logfile), json=False, max_bytes=400, backups=2)
        setup_logging(cfg)
        logger = logging.getLogger("yoho.test")
        for i in range(60):
            log_ev(logger, "info", "rooms scanned", total=i)

        rotated = sorted(p.name for p in self.logfile.parent.iterdir())

        self.assertIn("bot.log", rotated)
        self.assertTrue(any(name.startswith("bot.log.1") for name in rotated), rotated)

    def test_a_log_line_never_carries_the_token(self):
        setup_logging(LogConfig(level="DEBUG", file=str(self.logfile), json=True))
        logger = logging.getLogger("yoho.test")
        log_ev(logger, "info", "login ok", user="u-1001")
        text = self.logfile.read_text(encoding="utf-8")
        self.assertNotIn("token", text.lower())


class BundledServerTests(unittest.TestCase):
    def setUp(self):
        self.server = mock_server.MockServer("127.0.0.1", 0, room_count=30)

    def test_it_answers_the_handshake_login_and_room_list(self):
        self.assertEqual(self.server._reply(16, {}, 1)[0], 17)
        self.assertEqual(self.server._reply(32, {"token": "t"}, 2)[2]["userId"], "u-1001")
        ack, _, body = self.server._reply(48, {"page": 1, "pageSize": 10}, 3)
        self.assertEqual(ack, 49)
        self.assertEqual(len(body["rooms"]), 10)

    def test_the_room_list_pages_do_not_overlap(self):
        _, _, first = self.server._reply(48, {"page": 1, "pageSize": 10}, 1)
        _, _, second = self.server._reply(48, {"page": 2, "pageSize": 10}, 2)
        self.assertFalse({r["roomId"] for r in first["rooms"]} & {r["roomId"] for r in second["rooms"]})

    def test_a_share_of_joins_is_refused_with_a_code(self):
        codes = {self.server._reply(64, {"roomId": r["roomId"]}, 1)[2]["code"] for r in self.server.rooms}
        self.assertIn(0, codes)
        self.assertIn(1001, codes)

    def test_leave_and_ping_are_answered(self):
        self.assertEqual(self.server._reply(66, {"roomId": "R1"}, 1)[0], 67)
        self.assertEqual(self.server._reply(112, {}, 1)[0], 113)

    def test_an_unknown_opcode_gets_no_reply(self):
        self.assertIsNone(self.server._reply(200, {}, 1))

    def test_the_room_set_is_the_same_every_time_it_is_built(self):
        again = mock_server.MockServer("127.0.0.1", 0, room_count=30)
        self.assertEqual([r["roomId"] for r in self.server.rooms], [r["roomId"] for r in again.rooms])


if __name__ == "__main__":
    unittest.main()
