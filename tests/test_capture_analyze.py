import json
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import capture_analyze as ca  # noqa: E402
import capture_common as cc  # noqa: E402
from yoho.frames import FrameCodec  # noqa: E402

MAGIC, VERSION = b"YH", 1


def write_capture(path):
    """A session shaped like a real one: hello, login, lists, pings, joins, leave.

    The room list is deliberately the busiest server opcode so the ping/pong pairing
    cannot be found by counting: the reply to a ping has to be matched in time.
    """
    codec = FrameCodec(MAGIC, VERSION)
    records = []
    clock = [1000.0]

    def frame(direction, opcode, seq, body):
        clock[0] += 0.05
        payload = json.dumps(body).encode()
        records.append(cc.frame_record(clock[0], 1, direction, opcode, seq, 0, payload, MAGIC, VERSION))

    frame("c2s", 16, 1, {"deviceId": "d-1", "appVersion": "1.0"})
    frame("s2c", 17, 1, {"code": 0, "server": "local"})
    frame("c2s", 32, 2, {"deviceId": "d-1", "token": "t-1"})
    frame("s2c", 33, 2, {"code": 0, "userId": "u-1"})

    seq = 3
    for _ in range(6):  # the busiest server opcode in the window
        frame("c2s", 48, seq, {"page": 1, "pageSize": 50})
        frame("s2c", 49, seq, {"code": 0, "rooms": [{"roomId": f"R{seq}", "users": 10}]})
        seq += 1

    for _ in range(3):
        frame("c2s", 112, seq, {})
        frame("s2c", 113, seq, {"code": 0})
        seq += 1

    frame("c2s", 64, seq, {"roomId": "R1"})
    frame("s2c", 65, seq, {"code": 1001, "msg": "room is full"})
    seq += 1
    frame("c2s", 64, seq, {"roomId": "R2"})
    frame("s2c", 65, seq, {"code": 0, "roomId": "R2"})
    seq += 1
    frame("c2s", 66, seq, {"roomId": "R2"})
    frame("s2c", 67, seq, {"code": 0})

    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


class CaptureAnalyzeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = write_capture(pathlib.Path(self.tmp.name) / "capture.jsonl")
        self.analysis = ca.analyze(cc.load_records(self.path))
        self.roles = ca.suggest_roles(self.analysis)

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_recording_is_read_back_as_frames(self):
        self.assertEqual(len(self.analysis.frames), 28)
        self.assertEqual(self.analysis.raws, [])
        self.assertEqual(len(self.analysis.connections), 1)
        self.assertAlmostEqual(self.analysis.t1 - self.analysis.t0, 27 * 0.05, places=2)

    def test_the_opcode_table_holds_both_directions_with_their_fields(self):
        by_op = self.analysis.by_op
        self.assertEqual(by_op[(16, "c2s")].count, 1)
        self.assertEqual(by_op[(49, "s2c")].count, 6)
        self.assertEqual(by_op[(112, "c2s")].count, 3)
        self.assertEqual(by_op[(65, "s2c")].count, 2)
        self.assertEqual(sorted(by_op[(16, "c2s")].keys), ["appVersion", "deviceId"])

    def test_the_field_table_maps_wire_names_to_logical_ones(self):
        fields = ca.suggest_fields(self.analysis)
        self.assertEqual(fields["device_id"]["wire"], "deviceId")
        self.assertEqual(fields["token"]["wire"], "token")
        self.assertEqual(fields["room_id"]["wire"], "roomId")
        self.assertEqual(fields["page"]["wire"], "page")
        self.assertIn("c2s:op64", fields["room_id"]["seen_in"])

    def test_result_codes_are_collected_with_the_values_they_took(self):
        codes = ca.suggest_codes(self.analysis)
        self.assertEqual(codes["s2c:op65.code"], [0, 1001])
        self.assertEqual(codes["s2c:op17.code"], [0])

    def test_the_main_roles_are_named(self):
        self.assertEqual(self.roles["hello"]["opcode"], 16)
        self.assertEqual(self.roles["login"]["opcode"], 32)
        self.assertEqual(self.roles["room_list"]["opcode"], 48)
        self.assertEqual(self.roles["room_list_ack"]["opcode"], 49)
        self.assertEqual(self.roles["room_join"]["opcode"], 64)
        self.assertEqual(self.roles["room_leave"]["opcode"], 66)

    def test_the_ping_reply_is_paired_in_time_not_by_frequency(self):
        # The room-list reply appears twice as often as the pong in this capture.
        self.assertEqual(self.roles["ping"]["opcode"], 112)
        self.assertEqual(self.roles["pong"]["opcode"], 113,
                         "the reply to a ping must not be the busiest server opcode")
        self.assertEqual(self.roles["pong"]["confidence"], "high")
        self.assertIn("pings", self.roles["pong"]["evidence"])

    def test_pair_replies_returns_none_when_no_request_is_in_the_session(self):
        self.assertIsNone(ca.pair_replies([], [{"opcode": 112}]))

    def test_the_candidate_map_carries_the_learned_values(self):
        candidate = ca.build_map(self.analysis, None, "capture.jsonl")
        self.assertEqual(candidate["opcodes"]["pong"], 113)
        self.assertEqual(candidate["fields"]["room_id"], "roomId")
        self.assertEqual(candidate["capture"]["code_values"]["s2c:op65.code"], [0, 1001])
        self.assertEqual(candidate["capture"]["frames"], 28)
        self.assertIn("review before trusting", candidate["capture"]["notes"][0])

    def test_the_report_prints_every_section_a_reader_expects(self):
        rows = [("source", str(self.path)), ("source type", "jsonl")]
        report = ca.build_report(self.analysis, rows)
        for heading in ("CAPTURE SUMMARY", "OPCODES OBSERVED", "FIELD MAPPING", "INTEGER CODE VALUES",
                        "INFERRED OPCODE ROLES"):
            self.assertIn(heading, report)
        self.assertIn("113", report)


class SplitterTests(unittest.TestCase):
    def test_a_frame_split_across_chunks_is_put_back_together(self):
        codec = FrameCodec(MAGIC, VERSION)
        raw = codec.encode(64, 5, b'{"roomId":"R1"}')
        splitter = cc.Splitter(codec, "c2s", 1)

        first = splitter.feed(raw[:9], ts=1.0)
        second = splitter.feed(raw[9:], ts=1.1)

        self.assertEqual(first, [])
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0]["opcode"], 64)
        self.assertEqual(second[0]["json"], {"roomId": "R1"})
        self.assertEqual(splitter.frames, 1)

    def test_bytes_that_are_not_this_framing_are_recorded_raw(self):
        codec = FrameCodec(MAGIC, VERSION)
        splitter = cc.Splitter(codec, "s2c", 1)
        out = splitter.feed(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n", ts=2.0)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["kind"], "raw")
        self.assertIn("framing mismatch", out[0]["note"])
        self.assertTrue(splitter.raw_mode)


if __name__ == "__main__":
    unittest.main()
