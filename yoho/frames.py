"""Binary framing shared by the bot and the bundled mock server.

Wire layout (14-byte header, big endian):

    +-------+---------+-------+--------+-----------+----------+
    | magic | version | flags | opcode | seq (u32) | length   |
    | 2 B   | 1 B     | 1 B   | u16    | 4 B       | u32 (4B) |
    +-------+---------+-------+--------+-----------+----------+
    | payload (length bytes, usually UTF-8 JSON)               |
    +----------------------------------------------------------+
"""

from __future__ import annotations

import json
import struct
from typing import Any, NamedTuple

DEFAULT_MAGIC = b"YH"
DEFAULT_VERSION = 1
MAX_PAYLOAD = 32 * 1024 * 1024

HEADER = struct.Struct(">2sBBHII")
HEADER_SIZE = HEADER.size


class Frame(NamedTuple):
    opcode: int
    seq: int
    flags: int
    payload: bytes


def unpack_header(raw: bytes) -> tuple[bytes, int, int, int, int, int]:
    """Return (magic, version, flags, opcode, seq, length)."""
    return HEADER.unpack(raw)


class FrameCodec:
    """Encodes/decodes the header + payload framing."""

    def __init__(self, magic: bytes = DEFAULT_MAGIC, version: int = DEFAULT_VERSION) -> None:
        if len(magic) != 2:
            raise ValueError("magic must be exactly 2 bytes")
        self.magic = magic
        self.version = version

    def encode(self, opcode: int, seq: int = 0, payload: bytes = b"", flags: int = 0) -> bytes:
        if len(payload) > MAX_PAYLOAD:
            raise ValueError(f"payload too large: {len(payload)} bytes")
        return HEADER.pack(self.magic, self.version, flags, opcode, seq, len(payload)) + payload

    def parse_header(self, raw: bytes) -> tuple[int, int, int, int]:
        """Validate a raw header, return (flags, opcode, seq, length)."""
        magic, version, flags, opcode, seq, length = unpack_header(raw)
        if magic != self.magic:
            raise ValueError(f"bad frame magic: {magic!r} (expected {self.magic!r})")
        if version != self.version:
            raise ValueError(f"unsupported frame version: {version} (expected {self.version})")
        if length > MAX_PAYLOAD:
            raise ValueError(f"frame too large: {length} bytes")
        return flags, opcode, seq, length

    def decode(self, buf: bytearray) -> Frame | None:
        """Pop one frame out of ``buf`` (returns None when more bytes are needed)."""
        if len(buf) < HEADER_SIZE:
            return None
        flags, opcode, seq, length = self.parse_header(bytes(buf[:HEADER_SIZE]))
        if len(buf) < HEADER_SIZE + length:
            return None
        payload = bytes(buf[HEADER_SIZE:HEADER_SIZE + length])
        del buf[:HEADER_SIZE + length]
        return Frame(opcode=opcode, seq=seq, flags=flags, payload=payload)


def encode_json(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def decode_json(data: bytes) -> dict:
    if not data:
        return {}
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"_raw": data.hex()}
    if isinstance(value, dict):
        return value
    return {"value": value}
