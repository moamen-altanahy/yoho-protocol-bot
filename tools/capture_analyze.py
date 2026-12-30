#!/usr/bin/env python3
"""Analyze a capture.jsonl and produce the values needed for protocol_map.json.

    python3 tools/capture_analyze.py capture.jsonl
    python3 tools/capture_analyze.py capture.jsonl --timeline 60 \
        --report capture_report.md --write-map protocol_map.capture.json
    python3 tools/capture_analyze.py frida_capture.jsonl --source frida

It prints:
  * how many frames / connections / how long the capture is
  * a table of every opcode seen, per direction, with its top-level fields
  * the real field names (camelCase) with a suggested snake_case logical name
  * every integer "code"-looking field and the values it took
  * an inferred role for the main opcodes (hello / login / room_list / ...)
    with a confidence level and the reason behind it
  * a warning if the payloads are not JSON (gzip / zlib / encrypted / custom)

``--write-map`` writes a candidate protocol_map (existing map + everything
learned from the capture, with the evidence kept under a ``capture`` key).
Nothing is applied automatically - review the file, then copy what you trust
into protocol_map.json.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import collections
import json
import math
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import capture_common as cc  # noqa: E402
from yoho.frames import FrameCodec  # noqa: E402

PROJECT_ROOT = _HERE.parent

TOKEN_RE = re.compile(r"(token|auth|session|ticket|jwt|sign)", re.I)
DEVICE_RE = re.compile(r"(device|imei|oaid|android.?id|mac.?addr|uuid)", re.I)
ROOM_ID_RE = re.compile(r"^(room.?id|rid|roomid)$", re.I)
PAGE_RE = re.compile(r"^(page|page.?no|page.?num|page.?size|pagesize|offset|limit|cursor|index)$", re.I)
CODE_RE = re.compile(r"(code|ret|result|status|err|reason)", re.I)

# logical name -> wire-name candidates (compared case- and underscore-insensitively)
KNOWN_FIELDS: dict[str, list[str]] = {
    "device_id": ["deviceid", "device_id", "devid", "device", "imei", "oaid", "androidid"],
    "token": ["token", "authtoken", "accesstoken", "session", "sessionid", "ticket", "jwt", "sign"],
    "app_version": ["appversion", "app_version", "clientversion", "version", "ver"],
    "channel": ["channel", "source", "ch"],
    "page": ["page", "pageno", "pagenum", "pagen"],
    "page_size": ["pagesize", "page_size", "limit", "count", "size"],
    "room_id": ["roomid", "room_id", "rid"],
    "rooms": ["rooms", "roomlist", "list", "items", "data"],
    "code": ["code", "ret", "result", "status", "errcode", "errorcode"],
    "message": ["msg", "message", "msgtext", "errmsg", "errormsg"],
    "user_id": ["userid", "user_id", "uid"],
}


def norm_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def entropy(data: bytes) -> float:
    if not data:
        return 0.0
    counts = collections.Counter(data)
    n = len(data)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def payload_hint(payload: bytes) -> str:
    if payload[:2] == b"\x1f\x8b":
        return "gzip"
    if payload[:1] == b"\x78" and payload[1:2] in (b"\x01", b"\x5e", b"\x9c", b"\xda"):
        return "zlib"
    if len(payload) >= 16 and len(payload) % 16 == 0 and entropy(payload[:4096]) > 7.2:
        return "looks encrypted (AES block-sized, high entropy)"
    return "binary/unknown"


# --------------------------------------------------------------------------- stats

@dataclass
class OpStat:
    opcode: int
    direction: str
    count: int = 0
    lengths: list[int] = field(default_factory=list)
    keys: collections.Counter = field(default_factory=collections.Counter)
    subkeys: dict[str, set] = field(default_factory=dict)
    key_samples: dict[str, list] = field(default_factory=dict)
    key_types: dict[str, set] = field(default_factory=dict)
    samples: list[Any] = field(default_factory=list)
    first_ts: float | None = None
    last_ts: float | None = None

    def add(self, rec: dict) -> None:
        self.count += 1
        self.lengths.append(int(rec.get("len") or 0))
        ts = rec.get("ts")
        if ts is not None:
            if self.first_ts is None:
                self.first_ts = ts
            self.last_ts = ts
        body = rec.get("json")
        if isinstance(body, dict):
            for k, v in body.items():
                self.keys[k] += 1
                self.key_types.setdefault(k, set()).add(type(v).__name__)
                vals = self.key_samples.setdefault(k, [])
                if len(vals) < 3 and v not in vals:
                    vals.append(v)
                if isinstance(v, dict):
                    self.subkeys.setdefault(k, set()).update(v.keys())
            if len(self.samples) < 3:
                self.samples.append(body)
        elif len(self.samples) < 3 and body is not None:
            self.samples.append(body)

    @property
    def avg_len(self) -> float:
        return sum(self.lengths) / len(self.lengths) if self.lengths else 0.0


@dataclass
class Analysis:
    frames: list[dict]
    raws: list[dict]
    ciphers: list[dict]
    by_op: dict[tuple[int, str], OpStat]
    connections: set
    t0: float | None
    t1: float | None
    framing: dict


def _split_frida(records: list[dict]) -> list[dict]:
    """Turn frida socket chunk records into frame records."""
    codec = FrameCodec(b"YH", 1)
    splitters: dict[tuple, cc.Splitter] = {}
    out: list[dict] = []
    for rec in records:
        if rec.get("kind") == "socket" or ("fd" in rec and "b64" in rec and "kind" not in rec):
            fd = rec.get("fd", 0)
            direction = rec.get("dir", "c2s")
            key = (fd, direction)
            sp = splitters.get(key)
            if sp is None:
                sp = cc.Splitter(codec, direction, int(fd))
                splitters[key] = sp
            try:
                chunk = base64.b64decode(rec.get("b64", ""))
            except (binascii.Error, ValueError):
                continue
            out.extend(sp.feed(chunk, rec.get("ts")))
        else:
            out.append(rec)
    for sp in splitters.values():
        out.extend(sp.flush())
    return out


def analyze(records: list[dict], *, source: str = "auto") -> Analysis:
    if source == "frida":
        records = _split_frida(records)

    frames: list[dict] = []
    raws: list[dict] = []
    ciphers: list[dict] = []
    for rec in records:
        kind = rec.get("kind")
        if kind == "frame":
            frames.append(rec)
        elif kind == "raw":
            raws.append(rec)
        elif kind == "cipher":
            ciphers.append(rec)

    by_op: dict[tuple[int, str], OpStat] = {}
    conns: set = set()
    ts_all: list[float] = []
    magic_hex = None
    version = None
    for rec in frames:
        key = (int(rec.get("opcode", 0)), rec.get("dir", "?"))
        st = by_op.get(key)
        if st is None:
            st = OpStat(opcode=key[0], direction=key[1])
            by_op[key] = st
        st.add(rec)
        conns.add(rec.get("conn"))
        if rec.get("ts") is not None:
            ts_all.append(float(rec["ts"]))
        magic_hex = rec.get("magic", magic_hex)
        version = rec.get("version", version)

    return Analysis(
        frames=frames,
        raws=raws,
        ciphers=ciphers,
        by_op=by_op,
        connections=conns,
        t0=min(ts_all) if ts_all else None,
        t1=max(ts_all) if ts_all else None,
        framing={"magic": magic_hex or "5948", "version": version if version is not None else 1},
    )


# ------------------------------------------------------------------- heuristics

def pair_replies(seq: list[dict], requests: list[dict], max_reply_len: int = 16) -> tuple[int, int, int] | None:
    """Match each request to the first short server frame that follows it.

    A heartbeat reply is a small fixed-length frame that comes back right after its
    request, so pairing the two in time beats counting the busiest server opcode: in a
    session with a room list in it, the busiest server opcode is the list reply, not the
    answer to a ping. Returns (opcode, answers matched, requests considered).
    """
    position = {id(r): i for i, r in enumerate(seq)}
    answers: collections.Counter = collections.Counter()
    total = 0
    for req in requests:
        i = position.get(id(req))
        if i is None:
            continue
        total += 1
        for nxt in seq[i + 1:]:
            if nxt.get("dir") != "s2c":
                continue
            if int(nxt.get("len") or 0) <= max_reply_len:
                answers[int(nxt["opcode"])] += 1
            break
    if not answers or not total:
        return None
    opcode, matched = answers.most_common(1)[0]
    return opcode, matched, total


def suggest_roles(an: Analysis) -> dict[str, dict]:
    roles: dict[str, dict] = {}
    if not an.frames:
        return roles

    ordered = sorted(enumerate(an.frames), key=lambda p: (p[1].get("ts") or 0.0, p[0]))
    first_conn = collections.Counter(r.get("conn") for r in an.frames).most_common(1)[0][0]
    seq = [r for _, r in ordered if r.get("conn") == first_conn]
    pos = {id(r): i for i, r in enumerate(seq)}

    def add(role: str, rec: dict, confidence: str, why: str) -> None:
        if role in roles:
            return
        roles[role] = {
            "opcode": int(rec["opcode"]),
            "opcode_hex": hex(int(rec["opcode"])),
            "dir": rec.get("dir"),
            "confidence": confidence,
            "evidence": why,
            "sample": rec.get("json") or rec.get("text"),
        }

    c2s = [r for r in seq if r.get("dir") == "c2s"]
    s2c = [r for r in seq if r.get("dir") == "s2c"]

    if c2s:
        first_c2s = c2s[0]
        add("hello", first_c2s, "medium", "first client frame of the session")
        body = first_c2s.get("json") if isinstance(first_c2s.get("json"), dict) else {}
        if DEVICE_RE.search(" ".join(body.keys())) and not TOKEN_RE.search(" ".join(body.keys())):
            roles["hello"]["evidence"] += " (contains a device-ish field)"
        after = [r for r in s2c if pos[id(r)] > pos[id(first_c2s)]]
        if after:
            add("hello_ack", after[0], "medium", "first server frame after hello")

    for rec in c2s:
        body = rec.get("json")
        if isinstance(body, dict) and any(TOKEN_RE.search(k) for k in body):
            add("login", rec, "high", "client frame carrying a token/auth field")
            acks = [r for r in s2c if pos[id(r)] > pos[id(rec)]]
            if acks:
                add("login_ack", acks[0], "medium", "first server frame after login")
            break

    for rec in c2s:
        body = rec.get("json")
        if isinstance(body, dict) and any(PAGE_RE.match(k) for k in body):
            add("room_list", rec, "high", "client frame with paging fields")
            for r in s2c:
                if pos[id(r)] < pos[id(rec)]:
                    continue
                rb = r.get("json")
                if isinstance(rb, dict) and any(isinstance(v, list) and v for v in rb.values()):
                    add("room_list_ack", r, "high", "server frame with a list payload after room_list")
                    break
            if "room_list_ack" not in roles:
                after = [r for r in s2c if pos[id(r)] > pos[id(rec)]]
                if after:
                    add("room_list_ack", after[0], "low", "first server frame after room_list")
            break

    room_frames = []
    for rec in c2s:
        body = rec.get("json")
        if isinstance(body, dict) and any(ROOM_ID_RE.match(k) for k in body):
            room_frames.append(rec)
    if room_frames:
        add("room_join", room_frames[0], "high", "client frame carrying a room-id field")
        after = [r for r in s2c if pos[id(r)] > pos[id(room_frames[0])]]
        if after:
            add("room_join_ack", after[0], "low", "first server frame after room_join")
        later = [r for r in room_frames[1:] if int(r["opcode"]) != int(room_frames[0]["opcode"])]
        target = later[0] if later else (room_frames[1] if len(room_frames) > 1 else None)
        if target is not None:
            roles["room_leave"] = {
                "opcode": int(target["opcode"]),
                "opcode_hex": hex(int(target["opcode"])),
                "dir": target.get("dir"),
                "confidence": "medium" if later else "low",
                "evidence": (
                    "later client frame with a room-id field and a different opcode"
                    if later
                    else "second client frame carrying a room-id field"
                ),
                "sample": target.get("json") or target.get("text"),
            }
            after2 = [r for r in s2c if pos[id(r)] > pos[id(target)]]
            if after2:
                roles["room_leave_ack"] = {
                    "opcode": int(after2[0]["opcode"]),
                    "opcode_hex": hex(int(after2[0]["opcode"])),
                    "dir": after2[0].get("dir"),
                    "confidence": "low",
                    "evidence": "first server frame after room_leave",
                    "sample": after2[0].get("json") or after2[0].get("text"),
                }

    c2s_counts = collections.Counter(int(r["opcode"]) for r in c2s)
    for op, count in c2s_counts.most_common():
        if count < 3:
            break
        same = [r for r in c2s if int(r["opcode"]) == op]
        if all((r.get("len") or 0) <= 16 for r in same) and op != roles.get("hello", {}).get("opcode"):
            roles["ping"] = {
                "opcode": op,
                "opcode_hex": hex(op),
                "dir": "c2s",
                "confidence": "medium",
                "evidence": f"small payload opcode sent {count}x by the client",
                "sample": same[0].get("json") or same[0].get("text"),
            }
            paired = pair_replies(seq, same)
            if paired is not None:
                pong_op, answered, considered = paired
                roles["pong"] = {
                    "opcode": pong_op,
                    "opcode_hex": hex(pong_op),
                    "dir": "s2c",
                    "confidence": "high" if answered * 4 >= considered * 3 else "medium",
                    "evidence": (
                        f"short reply that follows {answered} of {considered} pings on the same "
                        "connection, paired in time rather than by frequency"
                    ),
                    "sample": None,
                }
            break

    return roles


def suggest_fields(an: Analysis) -> dict[str, dict]:
    seen: dict[str, set] = {}
    for st in an.by_op.values():
        for k in st.keys:
            seen.setdefault(k, set()).add((st.opcode, st.direction))
    suggestions: dict[str, dict] = {}
    for role, candidates in KNOWN_FIELDS.items():
        cand_norm = {norm_key(c) for c in candidates}
        for wire, where in seen.items():
            if norm_key(wire) in cand_norm:
                suggestions[role] = {
                    "wire": wire,
                    "seen_in": [f"{d}:op{op}" for op, d in sorted(where)],
                }
                break
    return suggestions


def suggest_codes(an: Analysis) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for (op, direction), st in sorted(an.by_op.items()):
        for k in st.keys:
            if not CODE_RE.search(k):
                continue
            ints = [s for s in st.key_samples.get(k, []) if isinstance(s, int) and not isinstance(s, bool)]
            if ints:
                out[f"{direction}:op{op}.{k}"] = sorted(set(ints))
    return out


# ---------------------------------------------------------------------- report

def fmt_val(v: Any, limit: int = 80) -> str:
    if isinstance(v, str) and len(v) > limit:
        return json.dumps(v[:limit] + "…", ensure_ascii=False)
    s = json.dumps(v, ensure_ascii=False)
    return s if len(s) <= limit else s[:limit] + "…"


def build_report(an: Analysis, rows: list[tuple[str, Any]]) -> str:
    lines: list[str] = []
    w = lines.append
    w("=" * 78)
    w("CAPTURE SUMMARY")
    w("=" * 78)
    for key, value in rows:
        w(f"  {key:<16}{value}")
    w(f"  {'framing':<16}magic={an.framing.get('magic')} version={an.framing.get('version')}")
    dur = (an.t1 - an.t0) if (an.t0 and an.t1) else 0.0
    w(f"  {'frames':<16}{len(an.frames)}  (raw chunks: {len(an.raws)}, cipher events: {len(an.ciphers)})")
    w(f"  {'connections':<16}{len(an.connections)}")
    w(f"  {'duration':<16}{dur:.1f}s")
    if an.t0:
        w(f"  {'first frame':<16}{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(an.t0))}")
    w("")

    if not an.frames:
        w("!! No frames were decoded.")
        w("   * If only raw chunks are listed below, the bytes do not match the current")
        w("     framing (magic/version/header). Inspect the raw hex, then adjust")
        w("     protocol_map.json -> framing, or run the analyzer with another")
        w("     --magic/--version guess.")
        if an.raws:
            w("")
            w("   raw sample:")
            for r in an.raws[:5]:
                w(f"     {r.get('dir')} len={r.get('len')} {r.get('note', '')}")
                w(f"       hex: {(r.get('hex') or '')[:160]}")
                if r.get("text"):
                    w(f"       txt: {r['text'][:160]!r}")
        w("")

    if an.by_op:
        w("=" * 78)
        w("OPCODES OBSERVED")
        w("=" * 78)
        w(f"  {'op':>5} {'hex':>6} {'dir':<4} {'n':>4} {'min/avg/max len':<17} fields")
        w("  " + "-" * 74)
        for (op, direction), st in sorted(an.by_op.items()):
            lens = f"{min(st.lengths)}/{st.avg_len:.0f}/{max(st.lengths)}"
            keys = ", ".join(f"{k}" + (f"({n})" if n < st.count else "") for k, n in st.keys.most_common(12))
            w(f"  {op:>5} {hex(op):>6} {direction:<4} {st.count:>4} {lens:<17} {keys or '—'}")
        w("")

        w("=" * 78)
        w("PAYLOAD DETAIL PER OPCODE")
        w("=" * 78)
        for (op, direction), st in sorted(an.by_op.items()):
            w(f"-- op {op} (0x{op:02x}) {direction} x{st.count} --")
            for k, n in st.keys.most_common(20):
                types = "/".join(sorted(st.key_types.get(k, {"?"})))
                samples = ", ".join(fmt_val(v) for v in st.key_samples.get(k, [])[:3])
                sub = ""
                if k in st.subkeys:
                    sub = f" subkeys=[{', '.join(sorted(st.subkeys[k])[:10])}]"
                w(f"   {k:<20} {types:<12} x{n:<4} {samples}{sub}")
            for s in st.samples[:2]:
                w(f"   sample: {fmt_val(s, 300)}")
            w("")

    fields = suggest_fields(an)
    if fields:
        w("=" * 78)
        w("FIELD MAPPING SUGGESTIONS")
        w("=" * 78)
        for role, info in sorted(fields.items()):
            w(f"  {role:<12} -> {info['wire']:<16} seen in {', '.join(info['seen_in'][:6])}")
        w("")

    codes = suggest_codes(an)
    if codes:
        w("=" * 78)
        w("INTEGER CODE VALUES SEEN")
        w("=" * 78)
        for k, vals in codes.items():
            w(f"  {k:<28} {vals}")
        w("")

    roles = suggest_roles(an)
    if roles:
        w("=" * 78)
        w("INFERRED OPCODE ROLES  (verify before trusting)")
        w("=" * 78)
        for role, info in roles.items():
            w(
                f"  {role:<15} -> {info['opcode']:>4} ({info['opcode_hex']:<6}) "
                f"{info.get('dir', '?'):<3} [{info.get('confidence')}] {info['evidence']}"
            )
        w("")

    if an.raws or any("json" not in r and r.get("len") for r in an.frames):
        w("=" * 78)
        w("NON-JSON PAYLOADS")
        w("=" * 78)
        hints = collections.Counter()
        for r in an.frames:
            if "json" in r or not r.get("len"):
                continue
            try:
                raw = base64.b64decode(r.get("b64", "")) if r.get("b64") else bytes.fromhex(r.get("hex", ""))
            except (binascii.Error, ValueError):
                raw = b""
            if raw:
                hints[payload_hint(raw)] += 1
        for hint, n in hints.most_common():
            w(f"  {n:>4} frames: {hint}")
        w("  -> if encrypted/gzip/zlib: hook the crypto layer with tools/frida_capture.js")
        w("     (it logs javax.crypto.Cipher.doFinal before encryption) or decode the")
        w("     payload inside the adapter.")
        w("")
        for r in [r for r in an.frames if "json" not in r][:3]:
            w(f"  sample op={r.get('opcode')} {r.get('dir')} len={r.get('len')}")
            w(f"    hex: {(r.get('hex') or r.get('b64', ''))[:160]}")
        w("")

    if an.ciphers:
        w("=" * 78)
        w("FRIDA CRYPTO EVENTS (Cipher.doFinal)")
        w("=" * 78)
        algs = collections.Counter()
        for c in an.ciphers:
            algs[(c.get("alg"), c.get("mode"))] += 1
        for (alg, mode), n in algs.most_common():
            w(f"  {n:>4} x {alg} mode={mode}")
        for c in an.ciphers[:4]:
            w(f"  --- {c.get('alg')} mode={c.get('mode')} ts={c.get('ts')}")
            for side in ("in", "out"):
                try:
                    raw = base64.b64decode(c.get(f"{side}_b64", ""))
                except Exception:  # noqa: BLE001
                    raw = b""
                try:
                    shown = raw.decode("utf-8")[:300]
                except UnicodeDecodeError:
                    shown = raw[:120].hex()
                w(f"      {side}: {shown}")
        w("")

    return "\n".join(lines) + "\n"


def build_map(an: Analysis, existing: dict | None, source_name: str) -> dict:
    existing = dict(existing or {})
    out: dict[str, Any] = {
        "framing": dict(existing.get("framing") or {}),
        "opcodes": dict(existing.get("opcodes") or {}),
        "fields": dict(existing.get("fields") or {}),
        "codes": dict(existing.get("codes") or {}),
    }
    out["framing"]["magic"] = an.framing.get("magic") or out["framing"].get("magic", "5948")
    out["framing"]["version"] = an.framing.get("version") or out["framing"].get("version", 1)

    roles = suggest_roles(an)
    for role, info in roles.items():
        out["opcodes"][role] = info["opcode"]

    for role, info in suggest_fields(an).items():
        out["fields"][role] = info["wire"]

    observed: dict[str, Any] = {}
    for (op, direction), st in sorted(an.by_op.items()):
        observed[f"{direction}:{op}"] = {
            "opcode": op,
            "opcode_hex": hex(op),
            "direction": direction,
            "count": st.count,
            "len": {"min": min(st.lengths), "max": max(st.lengths)},
            "keys": dict(st.keys),
            "samples": [fmt_val(s, 200) for s in st.samples[:2]],
        }

    out["capture"] = {
        "generated_from": source_name,
        "frames": len(an.frames),
        "connections": len(an.connections),
        "observed_opcodes": observed,
        "suggested_roles": roles,
        "suggested_fields": suggest_fields(an),
        "code_values": suggest_codes(an),
        "notes": [
            "opcodes/fields merged from capture evidence; review before trusting",
            "keep the original values for roles the capture could not identify",
        ],
    }
    return out


# ------------------------------------------------------------------------ CLI

def timeline(an: Analysis, limit: int = 60) -> list[str]:
    out = []
    frames = an.frames[:limit] if limit > 0 else an.frames
    for rec in frames:
        out.append(cc.one_line(rec))
    if limit and len(an.frames) > limit:
        out.append(f"... ({len(an.frames) - limit} more frames)")
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="capture_analyze.py",
        description="Analyze capture.jsonl and suggest protocol_map.json values",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("capture", help="capture.jsonl (or frida jsonl) file")
    p.add_argument("--source", choices=["auto", "jsonl", "frida"], default="auto")
    p.add_argument("--timeline", type=int, default=0, metavar="N")
    p.add_argument("--report", metavar="FILE")
    p.add_argument("--write-map", metavar="FILE")
    p.add_argument("--existing", metavar="FILE")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    path = Path(args.capture)
    if not path.exists():
        raise SystemExit(f"capture file not found: {path}")

    records = cc.load_records(path)
    source = args.source
    if source == "auto":
        sample = records[:50]
        source = (
            "frida"
            if any(r.get("kind") in ("socket", "cipher") or ("fd" in r and "kind" not in r) for r in sample)
            else "jsonl"
        )

    an = analyze(records, source=source)
    rows = [("source", str(path)), ("source type", source), ("records loaded", len(records))]
    report = build_report(an, rows)
    print(report)

    if args.timeline:
        print("=" * 78)
        print(f"TIMELINE (first {args.timeline} frames)")
        print("=" * 78)
        for line in timeline(an, args.timeline):
            print(line)
        print()

    if args.report:
        rp = Path(args.report)
        md = "# Capture report\n\n```text\n" + report + "```\n"
        if args.timeline:
            md += "\n## Timeline\n\n```text\n" + "\n".join(timeline(an, args.timeline)) + "\n```\n"
        rp.write_text(md, encoding="utf-8")
        print(f"[capture_analyze] report written to {rp}")

    if args.write_map:
        existing_path = Path(args.existing) if args.existing else (PROJECT_ROOT / "protocol_map.json")
        existing = None
        if existing_path.exists():
            try:
                existing = json.loads(existing_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                print(f"[capture_analyze] could not read {existing_path}: {exc}")
        payload = build_map(an, existing, path.name)
        mp = Path(args.write_map)
        mp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[capture_analyze] candidate map written to {mp}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
