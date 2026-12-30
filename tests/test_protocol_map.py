import json
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from yoho.adapter import ProtocolMap  # noqa: E402
from yoho.config import load_config  # noqa: E402
from yoho.errors import ProtocolError  # noqa: E402


class ProtocolMapTests(unittest.TestCase):
    def test_defaults_when_nothing_is_given(self):
        pmap = ProtocolMap({})
        self.assertEqual(pmap.op("ping"), 112)
        self.assertEqual(pmap.op("room_join"), 64)
        self.assertEqual(pmap.f("room_id"), "roomId")
        self.assertEqual(pmap.codes["ok"], 0)
        self.assertEqual(pmap.magic, b"YH")
        self.assertEqual(pmap.version, 1)

    def test_overrides_win_and_the_rest_falls_back(self):
        pmap = ProtocolMap({"opcodes": {"ping": 200}, "fields": {"room_id": "rid"}, "codes": {"ok": 1}})
        self.assertEqual(pmap.op("ping"), 200)
        self.assertEqual(pmap.op("pong"), 113, "an opcode the file does not mention keeps its default")
        self.assertEqual(pmap.f("room_id"), "rid")
        self.assertEqual(pmap.f("token"), "token")
        self.assertEqual(pmap.codes["ok"], 1)
        self.assertEqual(pmap.codes["room_full"], 1001)

    def test_framing_magic_is_read_from_hex(self):
        pmap = ProtocolMap({"framing": {"magic": "4142", "version": 4}})
        self.assertEqual(pmap.magic, b"AB")
        self.assertEqual(pmap.version, 4)

    def test_unknown_opcode_raises_a_protocol_error(self):
        pmap = ProtocolMap({})
        with self.assertRaises(ProtocolError):
            pmap.op("no_such_operation")

    def test_unknown_field_name_passes_through(self):
        self.assertEqual(ProtocolMap({}).f("nickname"), "nickname")

    def test_load_reads_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "map.json"
            path.write_text(json.dumps({"opcodes": {"hello": 1}, "framing": {"magic": "5948"}}), encoding="utf-8")
            pmap = ProtocolMap.load(path)
        self.assertEqual(pmap.op("hello"), 1)
        self.assertEqual(pmap.magic, b"YH")
        self.assertEqual(pmap.op("login"), 32)

    def test_load_falls_back_when_the_file_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            pmap = ProtocolMap.load(pathlib.Path(tmp) / "absent.json")
        self.assertEqual(pmap.op("login"), 32)

    def test_load_falls_back_when_the_file_is_not_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "map.json"
            path.write_text("{not json", encoding="utf-8")
            pmap = ProtocolMap.load(path)
        self.assertEqual(pmap.op("login"), 32)


class ConfigTests(unittest.TestCase):
    def test_the_shipped_example_config_loads(self):
        cfg = load_config(ROOT / "config.example.json")
        self.assertEqual(cfg.adapter, "direct")
        self.assertEqual(cfg.endpoint.port, 9000)
        self.assertEqual(cfg.join.dwell_seconds, 120)
        self.assertEqual(cfg.reconnect.factor, 2)
        self.assertEqual(cfg.heartbeat.max_missed, 3)
        self.assertFalse(cfg.log.json)
        self.assertEqual(cfg.auth.app_version, "PUT-YOUR-APP-VERSION",
                         "the example config must not carry a real app version")

    def test_a_partial_config_keeps_the_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "config.json"
            path.write_text(json.dumps({"endpoint": {"host": "10.0.0.1"}}), encoding="utf-8")
            cfg = load_config(path)
        self.assertEqual(cfg.endpoint.host, "10.0.0.1")
        self.assertEqual(cfg.endpoint.port, 9000)
        self.assertEqual(cfg.scan.interval_seconds, 60)

    def test_a_missing_config_is_an_error_not_a_default(self):
        with self.assertRaises(FileNotFoundError):
            load_config(ROOT / "no-such-config.json")


if __name__ == "__main__":
    unittest.main()
