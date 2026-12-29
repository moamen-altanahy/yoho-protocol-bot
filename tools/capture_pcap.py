#!/usr/bin/env python3
"""Turn a .pcap capture into capture.jsonl records.

Use this when the capture was taken on the device itself (tcpdump, PCAPdroid,
Wireshark) instead of through capture_proxy.py. It reassembles TCP payloads
per direction and feeds them to the same frame splitter as the proxy:

    tcpdump -i any -s 0 -w yoho.pcap host <SERVER_IP>
    python3 tools/capture_pcap.py yoho.pcap -o capture.jsonl

Supported: classic pcap (micro/nanosecond, either byte order), link types
Ethernet (1), raw IP (101), Linux SLL (113), Linux SLL2 (276) and BSD loopback
(0). pcapng is not supported — convert it first:
    editcap -F pcap in.pcapng out.pcap
"""

from __future__ import annotations

import argparse
import socket
import struct
import sys
import time
from pathlib import Path
from typing import Iterator

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import capture_common as cc  # noqa: E402
from yoho.frames import FrameCodec  # noqa: E402

PCAP_MAGICS = {
    b"\xd4\xc3\xb2\xa1": ("<", 1_000_000),
    b"\xa1\xb2\xc3\xd4": (">", 1_000_000),
    b"\x4d\x3c\xb2\xa1": ("<", 1_000_000_000),
    b"\xa1\xb2\x3c\x4d": (">", 1_000_000_000),
}

LINKTYPE_NULL = 0
LINKTYPE_ETHERNET = 1
LINKTYPE_RAW = 101
LINKTYPE_LINUX_SLL = 113
LINKTYPE_LINUX_SLL2 = 276


def iter_packets(path: Path) -> Iterator[tuple[float, int, bytes]]:
    """Yield (timestamp, linktype, frame_bytes) for each packet in a pcap."""
    with path.open("rb") as fh:
        gh = fh.read(24)
        if len(gh) < 24:
            raise SystemExit(f"{path}: file too short for a pcap header")
        magic = gh[:4]
        if magic == b"\x0a\x0d\x0d\x0a":
            raise SystemExit(
                f"{path}: this is a pcapng file — convert it first:\n"
                f"    editcap -F pcap {path.name} out.pcap"
            )
        if magic not in PCAP_MAGICS:
            raise SystemExit(f"{path}: unrecognised pcap magic {magic.hex()}")
        endian, frac_div = PCAP_MAGICS[magic]
        snaplen = struct.unpack(endian + "I", gh[16:20])[0]
        linktype = struct.unpack(endian + "I", gh[20:24])[0]

        pkt_hdr = struct.Struct(endian + "IIII")
        while True:
            raw = fh.read(16)
            if len(raw) < 16:
                return
            ts_sec, ts_frac, incl_len, _orig_len = pkt_hdr.unpack(raw)
            data = fh.read(incl_len)
            if len(data) < incl_len:
                return
            yield ts_sec + ts_frac / frac_div, linktype, data


def l3_payload(linktype: int, frame: bytes) -> bytes | None:
    """Strip the link-layer header, return the IP packet."""
    if linktype == LINKTYPE_ETHERNET:
        if len(frame) < 14:
            return None
        ethertype = struct.unpack(">H", frame[12:14])[0]
        off = 14
        while ethertype in (0x8100, 0x88A8):  # VLAN tags
            if len(frame) < off + 4:
                return None
            ethertype = struct.unpack(">H", frame[off + 2:off + 4])[0]
            off += 4
        return frame[off:]
    if linktype == LINKTYPE_RAW:
        return frame
    if linktype == LINKTYPE_NULL:
        return frame[4:] if len(frame) >= 4 else None
    if linktype == LINKTYPE_LINUX_SLL:
        return frame[16:] if len(frame) >= 16 else None
    if linktype == LINKTYPE_LINUX_SLL2:
        return frame[20:] if len(frame) >= 20 else None
    return None


def ip_tcp(packet: bytes) -> tuple[str, str, tuple[str, int], tuple[str, int], int, bytes] | None:
    """Return (src_ip, dst_ip, (src, sport), (dst, dport), tcp_flags, payload)."""
    if not packet:
        return None
    version = packet[0] >> 4
    if version == 4:
        if len(packet) < 20:
            return None
        ihl = (packet[0] & 0x0F) * 4
        total_len = struct.unpack(">H", packet[2:4])[0]
        proto = packet[9]
        if proto != 6:
            return None
        src_ip = socket.inet_ntoa(packet[12:16])
        dst_ip = socket.inet_ntoa(packet[16:20])
        ip_payload = packet[ihl:total_len] if total_len else packet[ihl:]
    elif version == 6:
        if len(packet) < 40:
            return None
        proto = packet[6]
        if proto != 6:
            return None
        src_ip = socket.inet_ntop(socket.AF_INET6, packet[8:24])
        dst_ip = socket.inet_ntop(socket.AF_INET6, packet[24:40])
        ip_payload = packet[40:]
    else:
        return None

    if len(ip_payload) < 20:
        return None
    sport, dport, _seq, _ack, off_flags = struct.unpack(">HHIIH", ip_payload[:14])
    data_off = (off_flags >> 12) * 4
    flags = off_flags & 0x01FF
    tcp_payload = ip_payload[data_off:]
    return src_ip, dst_ip, (src_ip, sport), (dst_ip, dport), flags, tcp_payload


def convert(pcap_path: Path, out_path: Path, codec: FrameCodec, *, decode: bool = True) -> int:
    splitters: dict[tuple, cc.Splitter] = {}
    pair_ids: dict[frozenset, int] = {}
    client_side: dict[frozenset, tuple[str, int]] = {}
    next_id = 1
    written = 0

    with cc.JsonlSink(out_path) as sink:
        for ts, linktype, frame in iter_packets(pcap_path):
            parsed = ip_tcp(l3_payload(linktype, frame) or b"")
            if parsed is None:
                continue
            src_ip, dst_ip, src, dst, flags, payload = parsed
            pair = frozenset((src, dst))
            if pair not in pair_ids:
                pair_ids[pair] = next_id
                next_id += 1
            conn = pair_ids[pair]

            # First SYN (without ACK) tells us which side is the client.
            if pair not in client_side:
                if flags & 0x02 and not flags & 0x10:
                    client_side[pair] = src
                elif payload:
                    client_side[pair] = src
            client = client_side.get(pair, src)
            direction = "c2s" if src == client else "s2c"

            key = (conn, direction)
            sp = splitters.get(key)
            if sp is None:
                sp = cc.Splitter(codec, direction, conn, decode=decode)
                splitters[key] = sp
            if not payload:
                continue
            for rec in sp.feed(payload, ts):
                sink.write(rec)
                written += 1

        for sp in splitters.values():
            for rec in sp.flush():
                sink.write(rec)
                written += 1

    return written


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="capture_pcap.py",
        description="Convert a pcap of the YoHo session into capture.jsonl",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("pcap", help="input .pcap file")
    p.add_argument("-o", "--out", default="capture.jsonl", help="output JSON Lines file")
    p.add_argument("--magic", default="5948", help="frame magic, hex")
    p.add_argument("--version", type=int, default=1, help="frame version byte")
    p.add_argument("--no-decode", action="store_true", help="raw chunks only")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    codec = FrameCodec(bytes.fromhex(args.magic), args.version)
    pcap_path = Path(args.pcap)
    if not pcap_path.exists():
        raise SystemExit(f"pcap not found: {pcap_path}")
    written = convert(pcap_path, Path(args.out), codec, decode=not args.no_decode)
    print(f"[capture_pcap] wrote {written} records to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
