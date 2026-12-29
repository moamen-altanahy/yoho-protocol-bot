"""TCP/TLS connection that speaks the binary framing."""

from __future__ import annotations

import asyncio
import ssl
from typing import Optional

from .errors import ConnectionClosed, ProtocolError
from .frames import HEADER_SIZE, Frame, FrameCodec


class FrameConnection:
    def __init__(
        self,
        codec: FrameCodec,
        host: str,
        port: int,
        *,
        tls: bool = False,
        tls_verify: bool = False,
        connect_timeout: float = 10.0,
        name: str = "yoho",
    ) -> None:
        self.codec = codec
        self.host = host
        self.port = int(port)
        self.tls = bool(tls)
        self.tls_verify = bool(tls_verify)
        self.connect_timeout = float(connect_timeout)
        self.name = name
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None

    # ------------------------------------------------------------------ state
    @property
    def is_open(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    # ------------------------------------------------------------------- open
    async def open(self) -> None:
        ssl_ctx = None
        if self.tls:
            ssl_ctx = ssl.create_default_context()
            if not self.tls_verify:
                ssl_ctx.check_hostname = False
                ssl_ctx.verify_mode = ssl.CERT_NONE
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port, ssl=ssl_ctx),
                timeout=self.connect_timeout,
            )
        except (OSError, asyncio.TimeoutError) as exc:
            self._reader = self._writer = None
            raise ConnectionClosed(f"cannot connect to {self.host}:{self.port}: {exc}") from exc

    async def close(self) -> None:
        writer, self._writer, self._reader = self._writer, None, None
        if writer is None:
            return
        try:
            writer.close()
            await asyncio.wait_for(writer.wait_closed(), timeout=3.0)
        except Exception:  # noqa: BLE001 — closing must never explode
            pass

    # ------------------------------------------------------------------- send
    async def send(self, opcode: int, seq: int = 0, payload: bytes = b"", flags: int = 0) -> None:
        if not self.is_open or self._writer is None:
            raise ConnectionClosed("socket is not open")
        self._writer.write(self.codec.encode(opcode, seq, payload, flags))
        try:
            await self._writer.drain()
        except (ConnectionError, OSError) as exc:
            raise ConnectionClosed(f"send failed: {exc}") from exc

    # ------------------------------------------------------------------- recv
    async def recv(self, timeout: Optional[float] = None) -> Frame:
        if self._reader is None:
            raise ConnectionClosed("socket is not open")
        coro = self._read_frame()
        if timeout is None:
            return await coro
        return await asyncio.wait_for(coro, timeout=timeout)

    async def _read_frame(self) -> Frame:
        assert self._reader is not None
        try:
            header = await self._reader.readexactly(HEADER_SIZE)
            flags, opcode, seq, length = self.codec.parse_header(header)
            payload = await self._reader.readexactly(length) if length else b""
        except asyncio.IncompleteReadError as exc:
            raise ConnectionClosed("peer closed the connection") from exc
        except (ConnectionError, OSError) as exc:
            raise ConnectionClosed(f"read failed: {exc}") from exc
        except ValueError as exc:
            raise ProtocolError(str(exc)) from exc
        return Frame(opcode=opcode, seq=seq, flags=flags, payload=payload)
