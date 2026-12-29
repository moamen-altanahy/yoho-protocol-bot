"""Protocol map + the direct (no-emulator) adapter.

The framing and opcodes are data-driven: everything the client needs to know
about the wire format lives in ``protocol_map.json`` so it can be corrected
after capturing traffic from the real client without touching this file.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import time
from pathlib import Path
from typing import Any

from .config import Config
from .errors import (
    AuthFailed,
    ConnectionClosed,
    JoinDenied,
    ProtocolError,
    RequestTimeout,
)
from .frames import Frame, FrameCodec, decode_json, encode_json
from .logging_setup import log_ev
from .transport import FrameConnection

log = logging.getLogger("yoho.adapter")

DEFAULT_OPCODES: dict[str, int] = {
    "hello": 16,
    "hello_ack": 17,
    "login": 32,
    "login_ack": 33,
    "room_list": 48,
    "room_list_ack": 49,
    "room_join": 64,
    "room_join_ack": 65,
    "room_leave": 66,
    "room_leave_ack": 67,
    "ping": 112,
    "pong": 113,
    "event": 128,
    "error": 255,
}

DEFAULT_FIELDS: dict[str, str] = {
    "device_id": "deviceId",
    "token": "token",
    "app_version": "appVersion",
    "channel": "channel",
    "page": "page",
    "page_size": "pageSize",
    "room_id": "roomId",
    "rooms": "rooms",
    "code": "code",
    "message": "msg",
    "user_id": "userId",
}

DEFAULT_CODES: dict[str, int] = {
    "ok": 0,
    "unauthorized": 401,
    "banned": 403,
    "room_full": 1001,
}


class ProtocolMap:
    """Logical operation names -> wire opcodes / field names / result codes."""

    def __init__(self, data: dict | None = None) -> None:
        data = data or {}
        self.opcodes = {**DEFAULT_OPCODES, **(data.get("opcodes") or {})}
        self.fields = {**DEFAULT_FIELDS, **(data.get("fields") or {})}
        self.codes = {**DEFAULT_CODES, **(data.get("codes") or {})}

        framing = data.get("framing") or {}
        magic = framing.get("magic", "5948")
        if isinstance(magic, str):
            magic = bytes.fromhex(magic)
        self.magic = bytes(magic)
        self.version = int(framing.get("version", 1))

    @classmethod
    def load(cls, path: str | Path) -> "ProtocolMap":
        p = Path(path)
        if not p.exists():
            log.warning("protocol map %s not found, using built-in defaults", p)
            return cls({})
        try:
            return cls(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("protocol map %s is unreadable (%s), using defaults", p, exc)
            return cls({})

    def op(self, name: str) -> int:
        try:
            return int(self.opcodes[name])
        except KeyError as exc:
            raise ProtocolError(f"opcode '{name}' is missing from the protocol map") from exc

    def f(self, name: str) -> str:
        return self.fields.get(name, name)


class Adapter:
    """Interface the room logic talks to."""

    name = "base"

    async def open(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    async def close(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    async def handshake(self) -> dict:
        raise NotImplementedError

    async def login(self) -> dict:
        raise NotImplementedError

    async def list_rooms(self, page: int, page_size: int) -> list[dict]:
        raise NotImplementedError

    async def join_room(self, room_id: str) -> dict:
        raise NotImplementedError

    async def leave_room(self, room_id: str) -> None:
        raise NotImplementedError

    async def ping(self) -> float:
        raise NotImplementedError

    def events(self) -> asyncio.Queue:
        raise NotImplementedError


class DirectAdapter(Adapter):
    """Talks the binary protocol straight over TCP/TLS."""

    name = "direct"

    def __init__(self, cfg: Config, pmap: ProtocolMap) -> None:
        self.cfg = cfg
        self.pmap = pmap
        self.codec = FrameCodec(pmap.magic, pmap.version)
        self.conn = FrameConnection(
            self.codec,
            cfg.endpoint.host,
            cfg.endpoint.port,
            tls=cfg.endpoint.tls,
            tls_verify=cfg.endpoint.tls_verify,
            connect_timeout=cfg.endpoint.connect_timeout,
        )
        self._seq = itertools.count(1)
        self._pending_seq: dict[int, asyncio.Future] = {}
        self._pending_op: dict[int, asyncio.Future] = {}
        self._events: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self._reader_task: asyncio.Task | None = None
        self.server_info: dict = {}
        self.user_id: str = ""

    # ------------------------------------------------------------ lifecycle
    async def open(self) -> None:
        await self.conn.open()
        self._reader_task = asyncio.create_task(self._read_loop(), name="yoho-reader")

    async def close(self) -> None:
        task, self._reader_task = self._reader_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._fail_pending(ConnectionClosed("adapter closed"))
        await self.conn.close()

    def _fail_pending(self, exc: Exception) -> None:
        for fut in list(self._pending_seq.values()) + list(self._pending_op.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending_seq.clear()
        self._pending_op.clear()

    # -------------------------------------------------------------- reading
    async def _read_loop(self) -> None:
        try:
            while True:
                frame = await self.conn.recv()
                self._dispatch(frame)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — connection dead, wake the waiters
            log_ev(log, "debug", "reader loop stopped", err=exc)
            self._fail_pending(ConnectionClosed(str(exc)))

    def _dispatch(self, frame: Frame) -> None:
        body = decode_json(frame.payload)

        fut = self._pending_seq.pop(frame.seq, None) if frame.seq else None
        if fut is None:
            fut = self._pending_op.pop(frame.opcode, None)
        if fut is not None and not fut.done():
            fut.set_result((frame, body))
            return

        if frame.opcode == self.pmap.op("ping"):
            asyncio.create_task(self.conn.send(self.pmap.op("pong"), frame.seq, frame.payload))
            return

        try:
            self._events.put_nowait((frame.opcode, body))
        except asyncio.QueueFull:
            log_ev(log, "warning", "event queue full, dropping frame", opcode=frame.opcode)

    # ------------------------------------------------------------ requests
    def _map_params(self, params: dict[str, Any]) -> dict[str, Any]:
        return {self.pmap.f(key): value for key, value in params.items() if value is not None}

    async def _request(self, op_key: str, ack_key: str, timeout: float | None = None, **params: Any) -> dict:
        timeout = float(timeout if timeout is not None else self.cfg.request_timeout_seconds)
        seq = next(self._seq)
        ack_opcode = self.pmap.op(ack_key)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending_seq[seq] = fut
        self._pending_op[ack_opcode] = fut
        try:
            await self.conn.send(self.pmap.op(op_key), seq, encode_json(self._map_params(params)))
            _, body = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise RequestTimeout(f"{op_key} timed out after {timeout:.1f}s") from exc
        finally:
            self._pending_seq.pop(seq, None)
            self._pending_op.pop(ack_opcode, None)
        return body

    # ---------------------------------------------------------------- calls
    async def handshake(self) -> dict:
        body = await self._request(
            "hello",
            "hello_ack",
            device_id=self.cfg.auth.device_id,
            app_version=self.cfg.auth.app_version,
            channel=self.cfg.auth.channel,
        )
        self.server_info = body
        return body

    async def login(self) -> dict:
        body = await self._request(
            "login",
            "login_ack",
            device_id=self.cfg.auth.device_id,
            token=self.cfg.auth.token,
            app_version=self.cfg.auth.app_version,
            channel=self.cfg.auth.channel,
        )
        code = body.get(self.pmap.f("code"), self.pmap.codes["ok"])
        if code != self.pmap.codes["ok"]:
            raise AuthFailed(f"login rejected: code={code} message={body.get(self.pmap.f('message'), '')}")
        self.user_id = str(body.get(self.pmap.f("user_id"), ""))
        return body

    async def list_rooms(self, page: int, page_size: int) -> list[dict]:
        body = await self._request("room_list", "room_list_ack", page=page, page_size=page_size)
        return self._extract_rooms(body)

    def _extract_rooms(self, body: dict) -> list[dict]:
        for key in (self.pmap.f("rooms"), "rooms", "list", "items"):
            value = body.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        nested = body.get("data")
        if isinstance(nested, dict):
            return self._extract_rooms(nested)
        return []

    async def join_room(self, room_id: str) -> dict:
        body = await self._request("room_join", "room_join_ack", room_id=room_id)
        code = body.get(self.pmap.f("code"), self.pmap.codes["ok"])
        if code != self.pmap.codes["ok"]:
            raise JoinDenied(int(code), str(body.get(self.pmap.f("message"), "")))
        return body

    async def leave_room(self, room_id: str) -> None:
        await self._request("room_leave", "room_leave_ack", room_id=room_id)

    async def ping(self) -> float:
        seq = next(self._seq)
        ack_opcode = self.pmap.op("pong")
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending_seq[seq] = fut
        self._pending_op[ack_opcode] = fut
        started = time.perf_counter()
        try:
            await self.conn.send(self.pmap.op("ping"), seq, encode_json({}))
            await asyncio.wait_for(fut, timeout=self.cfg.heartbeat.timeout_seconds)
        finally:
            self._pending_seq.pop(seq, None)
            self._pending_op.pop(ack_opcode, None)
        return (time.perf_counter() - started) * 1000.0

    def events(self) -> asyncio.Queue:
        return self._events
