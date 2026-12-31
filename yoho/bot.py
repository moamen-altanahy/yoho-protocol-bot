"""Session supervisor: connect, handshake, login, run loops, reconnect on failure."""

from __future__ import annotations

import asyncio
import logging
import random
import time

from .adapter import Adapter, DirectAdapter, ProtocolMap
from .boxes import BoxRunner
from .config import Config
from .errors import ConnectionClosed
from .logging_setup import log_ev
from .rooms import RoomRunner
from .state import State

log = logging.getLogger("yoho.bot")


def backoff_delay(attempt: int, cfg) -> float:
    base = cfg.base_delay * (cfg.factor ** attempt)
    capped = min(base, cfg.max_delay)
    spread = capped * cfg.jitter
    return max(0.1, capped + random.uniform(-spread, spread))


class Bot:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.state = State(cfg.state_file)
        self.pmap = ProtocolMap.load(cfg.protocol_map)

    def make_adapter(self) -> Adapter:
        if self.cfg.adapter == "direct":
            return DirectAdapter(self.cfg, self.pmap)
        raise ValueError(f"unknown adapter: {self.cfg.adapter!r}")

    # ------------------------------------------------------------------ run
    async def run(self, stop: asyncio.Event) -> None:
        attempt = 0
        max_attempts = int(self.cfg.reconnect.max_attempts or 0)

        while not stop.is_set():
            started = time.monotonic()
            try:
                await self._session(stop)
                attempt = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — every failure feeds the backoff
                if time.monotonic() - started >= 30.0:
                    attempt = 0  # the session was healthy for a while, restart the backoff
                if max_attempts and attempt >= max_attempts:
                    log_ev(log, "error", "giving up after max attempts", attempts=attempt, err=exc)
                    return
                delay = backoff_delay(attempt, self.cfg.reconnect)
                attempt += 1
                log_ev(
                    log,
                    "warning",
                    "session failed, reconnecting",
                    attempt=attempt,
                    delay=round(delay, 2),
                    err=exc,
                )
                try:
                    await asyncio.wait_for(stop.wait(), timeout=delay)
                    return
                except asyncio.TimeoutError:
                    continue

        log_ev(log, "info", "bot stopped")

    async def _session(self, stop: asyncio.Event) -> None:
        adapter = self.make_adapter()
        log_ev(
            log,
            "info",
            "connecting",
            host=self.cfg.endpoint.host,
            port=self.cfg.endpoint.port,
            adapter=adapter.name,
        )
        await adapter.open()
        try:
            info = await adapter.handshake()
            log_ev(log, "info", "handshake ok", server=info.get("server") or info.get("name") or "?")
            await adapter.login()
            log_ev(
                log,
                "info",
                "login ok",
                user=getattr(adapter, "user_id", "") or "-",
                mode=getattr(adapter, "auth_mode", "") or self.cfg.auth.mode,
            )

            runner = RoomRunner(adapter, self.cfg, self.state)
            tasks = [
                asyncio.create_task(self._heartbeat(adapter), name="heartbeat"),
                asyncio.create_task(runner.loop(), name="room-loop"),
            ]
            if self.cfg.boxes.enabled:
                box_runner = BoxRunner(adapter, self.cfg, self.state)
                tasks.append(asyncio.create_task(box_runner.loop(), name="box-loop"))
                log_ev(log, "info", "box loop started", interval=self.cfg.boxes.interval_seconds)
            stop_task = asyncio.create_task(stop.wait(), name="stop")
            try:
                done, _ = await asyncio.wait([stop_task, *tasks], return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if task is stop_task:
                        continue
                    exc = task.exception()
                    if exc is not None:
                        raise exc
            finally:
                for task in [*tasks, stop_task]:
                    task.cancel()
                await asyncio.gather(*tasks, stop_task, return_exceptions=True)
        finally:
            await adapter.close()

    async def _heartbeat(self, adapter: Adapter) -> None:
        hb = self.cfg.heartbeat
        missed = 0
        while True:
            await asyncio.sleep(hb.interval_seconds)
            try:
                rtt = await adapter.ping()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                missed += 1
                log_ev(log, "warning", "ping failed", missed=missed, err=exc)
                if missed >= int(hb.max_missed):
                    raise ConnectionClosed(f"heartbeat failed {missed} times in a row")
            else:
                missed = 0
                log_ev(log, "debug", "ping ok", rtt_ms=round(rtt, 1))
