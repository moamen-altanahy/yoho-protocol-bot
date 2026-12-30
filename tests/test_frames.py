import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from yoho.frames import (  # noqa: E402
    HEADER,
    HEADER_SIZE,
    MAX_PAYLOAD,
    FrameCodec,
    decode_json,
    encode_json,
    unpack_header,
)


class FrameCodecTests(unittest.TestCase):
    def setUp(self):
        self.codec = FrameCodec(b"YH", 1)

    def test_round_trip_keeps_every_header_field(self):
        payload = encode_json({"roomId": "R00087", "name": "Aswan Chat"})
        raw = self.codec.encode(64, 7, payload, flags=3)
        buf = bytearray(raw)

        frame = self.codec.decode(buf)

        self.assertIsNotNone(frame)
        self.assertEqual(frame.opcode, 64)
        self.assertEqual(frame.seq, 7)
        self.assertEqual(frame.flags, 3)
        self.assertEqual(frame.payload, payload)
        self.assertEqual(len(buf), 0, "decode must consume exactly one frame")
        self.assertEqual(decode_json(frame.payload)["roomId"], "R00087")

    def test_header_is_fourteen_bytes_and_big_endian(self):
        raw = self.codec.encode(16, 1, b"{}")
        magic, version, flags, opcode, seq, length = unpack_header(raw[:HEADER_SIZE])

        self.assertEqual(HEADER_SIZE, 14)
        self.assertEqual(len(raw), HEADER_SIZE + 2)
        self.assertEqual((magic, version, flags, opcode, seq, length), (b"YH", 1, 0, 16, 1, 2))

    def test_bad_magic_is_refused(self):
        raw = bytearray(FrameCodec(b"XX", 1).encode(1, 1, b""))
        with self.assertRaises(ValueError):
            self.codec.decode(raw)

    def test_bad_version_is_refused(self):
        raw = bytearray(FrameCodec(b"YH", 9).encode(1, 1, b""))
        with self.assertRaises(ValueError):
            self.codec.decode(raw)

    def test_truncated_header_waits_for_more_bytes(self):
        raw = self.codec.encode(1, 1, b"{}")
        buf = bytearray(raw[: HEADER_SIZE - 1])
        self.assertIsNone(self.codec.decode(buf))

    def test_partial_payload_waits_for_more_bytes(self):
        raw = self.codec.encode(1, 1, b'{"a":1}')
        buf = bytearray(raw[:-1])
        self.assertIsNone(self.codec.decode(buf))
        self.assertEqual(len(buf), len(raw) - 1, "nothing may be consumed before the frame is whole")

    def test_two_frames_in_one_buffer_come_out_in_order(self):
        buf = bytearray(self.codec.encode(16, 1, b"{}") + self.codec.encode(17, 2, b"{}"))
        first = self.codec.decode(buf)
        second = self.codec.decode(buf)
        self.assertEqual((first.opcode, first.seq), (16, 1))
        self.assertEqual((second.opcode, second.seq), (17, 2))
        self.assertIsNone(self.codec.decode(buf))

    def test_oversized_payload_is_refused_on_encode(self):
        with self.assertRaises(ValueError):
            self.codec.encode(1, 1, b"x" * (MAX_PAYLOAD + 1))

    def test_oversized_declared_length_is_refused_on_parse(self):
        raw = bytearray(HEADER.pack(b"YH", 1, 0, 1, 1, MAX_PAYLOAD + 1))
        with self.assertRaises(ValueError):
            self.codec.decode(raw)

    def test_magic_must_be_two_bytes(self):
        with self.assertRaises(ValueError):
            FrameCodec(b"Y", 1)

    def test_decode_json_falls_back_on_anything_that_is_not_an_object(self):
        self.assertEqual(decode_json(b""), {})
        self.assertEqual(decode_json(b"not json at all"), {"_raw": b"not json at all".hex()})
        self.assertEqual(decode_json(b"[1, 2]"), {"value": [1, 2]})
        self.assertEqual(decode_json(b'{"a": 1}'), {"a": 1})

    def test_encode_json_keeps_arabic_text_readable(self):
        payload = encode_json({"name": "القاهرة"})
        self.assertEqual(decode_json(payload)["name"], "القاهرة")


if __name__ == "__main__":
    unittest.main()
