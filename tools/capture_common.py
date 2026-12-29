"""Shared helpers for the capture tooling (proxy / pcap / frida / analyzer).

Everything here is stdlib-only, same as the rest of the project. Records are
JSON objects, one per line, in ``capture.jsonl``:

    {"ts": 1767..., "conn": 1, "dir": "c2s", "kind": "frame",
     "opcode": 16, "seq": 1, "flags": 0, "len": 23, "json": {...}, "b64": "..."}

    {"ts": 1767..., "conn": 1, "dir": "s2c", "kind": "raw",
     "len": 512, "hex": "…", "b64": "…", "note": "bad frame magic: …"}
"""

from __future__ import annotations

import base64
import json
import sys
import time
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from yoho.frames import HEADER_SIZE, FrameCodec  # noqa: E402

MAX_STORED_B64 = 256 * 1024   # keep at most 256 KB of payload per record
MAX_HEX = 512                 # bytes shown as hex when payload isn't JSON/text
PREVIEW_CHARS = 4096


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def unb64(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def _printable(text: str) -> bool:
    sample = text[:512]
    if not sample:
        return True
    return all(ch.isprintable() or ch in "\r\n\t" for ch in sample)


def _store_payload(rec: dict, payload: bytes) -> None:
    if not payload:
        return
    stored = payload[:MAX_STORED_B64]
    rec["b64"] = b64(stored)
    if len(payload) > MAX_STORED_B64:
        rec["b64_truncated"] = True


def frame_record(
    ts: float,
    conn: int,
    direction: str,
    opcode: int,
    seq: int,
    flags: int,
    payload: bytes,
    magic: bytes,
    version: int,
) -> dict:
    rec: dict[str, Any] = {
        "ts": round(float(ts), 3),
        "conn": conn,
        "dir": direction,
        "kind": "frame",
        "opcode": int(opcode),
        "seq": int(seq),
        "flags": int(flags),
        "len": len(payload),
        "magic": magic.hex(),
        "version": int(version),
    }
    obj: Any = None
    if payload:
        try:
            obj = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            obj = None
    if obj is not None:
        rec["json"] = obj
    elif payload:
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is not None and _printable(text):
            rec["text"] = text[:PREVIEW_CHARS]
        else:
            rec["hex"] = payload[:MAX_HEX].hex()
    _store_payload(rec, payload)
    return rec


def raw_record(
    ts: float,
    conn: int,
    direction: str,
    data: bytes,
    *,
    note: str | None = None,
) -> dict:
    rec: dict[str, Any] = {
        "ts": round(float(ts), 3),
        "conn": conn,
        "dir": direction,
        "kind": "raw",
        "len": len(data),
    }
    if note:
        rec["note"] = note
    if data:
        rec["hex"] = data[:MAX_HEX].hex()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is not None and _printable(text):
            rec["text"] = text[:PREVIEW_CHARS]
        _store_payload(rec, data)
    return rec


class Splitter:
    """Incrementally split one direction of a byte stream into frame records.

    If the bytes stop looking like the project framing (bad magic / bad
    version / oversized length), the splitter falls back to ``raw`` mode and
    dumps everything from then on as raw records — so a different or encrypted
    protocol still gets captured instead of being silently dropped.
    """

    def __init__(
        self,
        codec: FrameCodec,
        direction: str,
        conn: int,
        *,
        decode: bool = True,
    ) -> None:
        self.codec = codec
        self.direction = direction
        self.conn = conn
        self.decode = decode
        self.buf = bytearray()
        self.raw_mode = not decode
        self.frames = 0
        self.dropped = 0

    def feed(self, chunk: bytes, ts: float | None = None) -> list[dict]:
        ts = time.time() if ts is None else ts
        out: list[dict] = []
        if self.raw_mode:
            if chunk:
                out.append(raw_record(ts, self.conn, self.direction, chunk))
            return out

        self.buf += chunk
        while len(self.buf) >= HEADER_SIZE:
            try:
                flags, opcode, seq, length = self.codec.parse_header(
                    bytes(self.buf[:HEADER_SIZE])
                )
            except ValueError as exc:
                out.append(
                    raw_record(
                        ts,
                        self.conn,
                        self.direction,
                        bytes(self.buf),
                        note=f"framing mismatch: {exc}",
                    )
                )
                self.buf.clear()
                self.raw_mode = True
                break
            if len(self.buf) < HEADER_SIZE + length:
                break
            payload = bytes(self.buf[HEADER_SIZE:HEADER_SIZE + length])
            del self.buf[:HEADER_SIZE + length]
            out.append(
                frame_record(
                    ts,
                    self.conn,
                    self.direction,
                    opcode,
                    seq,
                    flags,
                    payload,
                    self.codec.magic,
                    self.codec.version,
                )
            )
            self.frames += 1
        return out

    def flush(self, ts: float | None = None) -> list[dict]:
        """Call on connection close: emit whatever is left in the buffer."""
        if not self.buf:
            return []
        ts = time.time() if ts is None else ts
        rec = raw_record(
            ts,
            self.conn,
            self.direction,
            bytes(self.buf),
            note="partial frame at end of stream",
        )
        self.buf.clear()
        return [rec]


class JsonlSink:
    """Append-only JSON Lines writer (one record per line, flushed)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open("a", encoding="utf-8")
        self.count = 0

    def write(self, rec: dict) -> None:
        self._fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self._fh.flush()
        self.count += 1

    def write_many(self, records: list[dict]) -> None:
        for rec in records:
            self.write(rec)

    def close(self) -> None:
        try:
            self._fh.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self) -> "JsonlSink":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def load_records(path: str | Path) -> list[dict]:
    records: list[dict] = []
    p = Path(path)
    with p.open("r", encoding="utf-8", errors="replace") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                records.append(rec)
    return records


def one_line(rec: dict) -> str:
    """Compact human-readable summary for live console output."""
    ts = rec.get("ts")
    when = time.strftime("%H:%M:%S", time.localtime(ts)) if ts else "--:--:--"
    direction = rec.get("dir", "?")
    conn = rec.get("conn", rec.get("fd", "?"))
    if rec.get("kind") == "frame":
        body = rec.get("json")
        if body is None:
            body = rec.get("text") or rec.get("hex", "")
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        body = str(body)
        if len(body) > 200:
            body = body[:200] + "…"
        return (
            f"[{when}] conn{conn} {direction} op={rec.get('opcode')} "
            f"seq={rec.get('seq')} len={rec.get('len')} {body}"
        )
    data = rec.get("text") or rec.get("hex", "")[:120]
    return f"[{when}] conn{conn} {direction} RAW len={rec.get('len')} {data}"
