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
import uuid
from pathlib import Path
from typing import Any

from .config import Config
from .errors import (
    AuthFailed,
    BoxDenied,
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
    "box_list": 80,
    "box_list_ack": 81,
    "box_open": 82,
    "box_open_ack": 83,
    "ping": 112,
    "pong": 113,
    "event": 128,
    "error": 255,
}

DEFAULT_FIELDS: dict[str, str] = {
    "device_id": "deviceId",
    "token": "token",
    "account": "account",
    "password": "password",
    "app_version": "appVersion",
    "channel": "channel",
    "page": "page",
    "page_size": "pageSize",
    "room_id": "roomId",
    "rooms": "rooms",
    "box_id": "boxId",
    "box_type": "boxType",
    "box_name": "boxName",
    "boxes": "boxes",
    "count": "count",
    "cost": "cost",
    "balance": "balance",
    "rewards": "rewards",
    "reward_id": "rewardId",
    "reward_name": "rewardName",
    "reward_count": "rewardCount",
    "code": "code",
    "message": "msg",
    "user_id": "userId",
}

DEFAULT_CODES: dict[str, int] = {
    "ok": 0,
    "unauthorized": 401,
    "insufficient": 402,
    "banned": 403,
    "rate_limited": 429,
    "room_full": 1001,
    "box_empty": 1002,
    "box_locked": 1003,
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

    def has_op(self, name: str) -> bool:
        return name in self.opcodes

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

    async def list_boxes(self, page: int, page_size: int) -> list[dict]:
        raise NotImplementedError

    async def open_box(self, box_id: str, count: int = 1, box_type: str = "") -> dict:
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
        self.device_id: str = (cfg.auth.device_id or "").strip() or f"yoho-{uuid.uuid4().hex[:16]}"
        self.session_token: str = cfg.auth.token or ""
        self.auth_mode: str = ""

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
            device_id=self.device_id,
            app_version=self.cfg.auth.app_version,
            channel=self.cfg.auth.channel,
        )
        self.server_info = body
        return body

    def _login_params(self, use_password: bool) -> dict[str, Any]:
        a = self.cfg.auth
        params: dict[str, Any] = {
            "device_id": self.device_id,
            "app_version": a.app_version,
            "channel": a.channel,
        }
        if use_password:
            params["account"] = a.account
            params["password"] = a.password
        else:
            params["token"] = self.session_token
        return params

    async def _login_request(self, use_password: bool) -> dict:
        op_key, ack_key = "login", "login_ack"
        if use_password and self.pmap.has_op("login_password"):
            op_key, ack_key = "login_password", "login_password_ack"
        return await self._request(op_key, ack_key, **self._login_params(use_password))

    async def login(self) -> dict:
        a = self.cfg.auth
        mode = (a.mode or "token").lower()
        has_credentials = bool(a.account and a.password)

        if mode == "password":
            use_password = True
        elif mode == "auto":
            use_password = not bool(self.session_token)
        else:
            use_password = not self.session_token and has_credentials

        if use_password and not has_credentials:
            raise AuthFailed("password login needs auth.account and auth.password")

        body = await self._login_request(use_password)
        code = body.get(self.pmap.f("code"), self.pmap.codes["ok"])

        # a stale cached token can be rejected -> fall back to the credentials
        if code != self.pmap.codes["ok"] and not use_password and has_credentials:
            log_ev(log, "warning", "token login rejected, retrying with account+password", code=code)
            body = await self._login_request(True)
            code = body.get(self.pmap.f("code"), self.pmap.codes["ok"])
            use_password = True

        if code != self.pmap.codes["ok"]:
            raise AuthFailed(f"login rejected: code={code} message={body.get(self.pmap.f('message'), '')}")

        self.auth_mode = "password" if use_password else "token"
        self.user_id = str(body.get(self.pmap.f("user_id"), ""))

        token = body.get(self.pmap.f("token"))
        if token:
            self.session_token = str(token)
            if a.cache_token:
                a.token = self.session_token
        return body

    async def list_rooms(self, page: int, page_size: int) -> list[dict]:
        body = await self._request("room_list", "room_list_ack", page=page, page_size=page_size)
        return self._extract_list(body, "rooms")

    def _extract_list(self, body: dict, name: str) -> list[dict]:
        keys = [self.pmap.f(name), name]
        if name == "rooms":
            keys += ["list", "items"]
        else:
            keys += ["list", "items", "data"]
        for key in keys:
            value = body.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        nested = body.get("data")
        if isinstance(nested, dict):
            return self._extract_list(nested, name)
        return []

    def _extract_rooms(self, body: dict) -> list[dict]:
        return self._extract_list(body, "rooms")

    async def join_room(self, room_id: str) -> dict:
        body = await self._request("room_join", "room_join_ack", room_id=room_id)
        code = body.get(self.pmap.f("code"), self.pmap.codes["ok"])
        if code != self.pmap.codes["ok"]:
            raise JoinDenied(int(code), str(body.get(self.pmap.f("message"), "")))
        return body

    async def leave_room(self, room_id: str) -> None:
        await self._request("room_leave", "room_leave_ack", room_id=room_id)

    async def list_boxes(self, page: int = 1, page_size: int = 50) -> list[dict]:
        body = await self._request("box_list", "box_list_ack", page=page, page_size=page_size)
        return self._extract_list(body, "boxes")

    async def open_box(self, box_id: str, count: int = 1, box_type: str = "") -> dict:
        params: dict[str, Any] = {"box_id": box_id, "count": int(count)}
        if box_type:
            params["box_type"] = box_type
        body = await self._request("box_open", "box_open_ack", **params)
        code = body.get(self.pmap.f("code"), self.pmap.codes["ok"])
        if code != self.pmap.codes["ok"]:
            raise BoxDenied(int(code), str(body.get(self.pmap.f("message"), "")))
        return body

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
