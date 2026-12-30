import json
import pathlib
import socket
import struct
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import capture_common as cc  # noqa: E402
import capture_pcap  # noqa: E402
from yoho.frames import FrameCodec  # noqa: E402

MAGIC, VERSION = b"YH", 1
LINKTYPE_RAW = 101


def ip_tcp_packet(payload, sport=41000, dport=9000):
    tcp = struct.pack(">HHIIBBHHH", sport, dport, 1, 1, 0x50, 0x18, 8192, 0, 0) + payload
    total = 20 + len(tcp)
    ip = struct.pack(">BBHHHBBH4s4s", 0x45, 0, total, 1, 0x4000, 64, 6, 0,
                     socket.inet_aton("10.0.0.1"), socket.inet_aton("10.0.0.2"))
    return ip + tcp


def write_pcap(path, packets, linktype=LINKTYPE_RAW):
    with path.open("wb") as fh:
        fh.write(struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, linktype))
        for i, data in enumerate(packets):
            fh.write(struct.pack("<IIII", 1700000000 + i, 0, len(data), len(data)))
            fh.write(data)


class PcapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_one_frame_in_a_packet_becomes_one_record(self):
        codec = FrameCodec(MAGIC, VERSION)
        frame = codec.encode(64, 5, b'{"roomId":"R1"}')
        pcap = self.dir / "in.pcap"
        out = self.dir / "out.jsonl"
        write_pcap(pcap, [ip_tcp_packet(frame)])

        written = capture_pcap.convert(pcap, out, codec)

        records = cc.load_records(out)
        self.assertEqual(written, 1)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["opcode"], 64)
        self.assertEqual(records[0]["seq"], 5)
        self.assertEqual(records[0]["json"], {"roomId": "R1"})
        self.assertEqual(records[0]["dir"], "c2s")

    def test_two_packets_in_one_direction_are_read_in_order(self):
        codec = FrameCodec(MAGIC, VERSION)
        pcap = self.dir / "in.pcap"
        out = self.dir / "out.jsonl"
        write_pcap(pcap, [
            ip_tcp_packet(codec.encode(16, 1, b"{}")),
            ip_tcp_packet(codec.encode(32, 2, b'{"token":"t"}')),
        ])

        capture_pcap.convert(pcap, out, codec)

        self.assertEqual([r["opcode"] for r in cc.load_records(out)], [16, 32])

    def test_a_packet_that_is_not_this_protocol_is_kept_as_raw(self):
        codec = FrameCodec(MAGIC, VERSION)
        pcap = self.dir / "in.pcap"
        out = self.dir / "out.jsonl"
        write_pcap(pcap, [ip_tcp_packet(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")])

        capture_pcap.convert(pcap, out, codec)

        records = cc.load_records(out)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["kind"], "raw")
        self.assertIn("framing mismatch", records[0]["note"])

    def test_an_ethernet_capture_is_understood_too(self):
        codec = FrameCodec(MAGIC, VERSION)
        pcap = self.dir / "in.pcap"
        out = self.dir / "out.jsonl"
        ethernet = b"\x00" * 12 + b"\x08\x00" + ip_tcp_packet(codec.encode(112, 3, b"{}"))
        write_pcap(pcap, [ethernet], linktype=1)

        capture_pcap.convert(pcap, out, codec)

        self.assertEqual([r["opcode"] for r in cc.load_records(out)], [112])


if __name__ == "__main__":
    unittest.main()
