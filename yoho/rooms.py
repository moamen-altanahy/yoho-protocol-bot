"""Room model, filtering, scanning and the join/dwell loop."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from .adapter import Adapter
from .config import Config, ScanConfig
from .errors import ConnectionClosed, JoinDenied
from .logging_setup import log_ev
from .state import State

log = logging.getLogger("yoho.rooms")


def _first(data: dict, keys: tuple[str, ...], default: Any = None) -> Any:
    for key in keys:
        if key in data and data[key] not in (None, ""):
            return data[key]
    return default


@dataclass
class Room:
    room_id: str
    name: str
    users: int = 0
    locked: bool = False
    language: str = ""
    tags: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> "Room | None":
        room_id = str(_first(raw, ("roomId", "room_id", "id", "rid"), "") or "").strip()
        if not room_id:
            return None

        name = str(_first(raw, ("name", "roomName", "room_name", "title"), room_id))

        users_raw = _first(raw, ("users", "userCount", "user_count", "online", "memberCount", "hot"), 0)
        try:
            users = int(users_raw)
        except (TypeError, ValueError):
            users = 0

        locked = bool(_first(raw, ("locked", "isLocked", "is_locked", "hasPassword", "passwordProtected"), False))

        tags_raw = _first(raw, ("tags", "labels", "categories"), [])
        if isinstance(tags_raw, str):
            tags = [t.strip() for t in tags_raw.split(",") if t.strip()]
        elif isinstance(tags_raw, (list, tuple)):
            tags = [str(t) for t in tags_raw]
        else:
            tags = []

        language = str(_first(raw, ("lang", "language", "area", "country"), "") or "")

        return cls(
            room_id=room_id,
            name=name,
            users=users,
            locked=locked,
            language=language,
            tags=tags,
            raw=raw,
        )


class RoomFilter:
    def __init__(self, cfg: ScanConfig) -> None:
        self.cfg = cfg

    def _blob(self, room: Room) -> str:
        return (room.name + " " + " ".join(room.tags)).lower()

    def accept(self, room: Room) -> bool:
        cfg = self.cfg
        if room.users < cfg.min_users or room.users > cfg.max_users:
            return False
        if cfg.skip_locked and room.locked:
            return False
        if cfg.language and room.language and room.language.lower() != cfg.language.lower():
            return False

        blob = self._blob(room)
        if cfg.exclude_keywords and any(word.lower() in blob for word in cfg.exclude_keywords):
            return False
        if cfg.keywords and not any(word.lower() in blob for word in cfg.keywords):
            return False
        return True

    def score(self, room: Room) -> float:
        score = float(room.users)
        if self.cfg.keywords:
            blob = self._blob(room)
            score += 10_000.0 * sum(1 for word in self.cfg.keywords if word.lower() in blob)
        return score


class RoomScanner:
    def __init__(self, adapter: Adapter, cfg: Config) -> None:
        self.adapter = adapter
        self.cfg = cfg
        self.filter = RoomFilter(cfg.scan)

    async def scan(self) -> list[Room]:
        seen: dict[str, Room] = {}
        for page in range(1, max(1, int(self.cfg.scan.pages)) + 1):
            raw_rooms = await self.adapter.list_rooms(page, int(self.cfg.scan.page_size))
            if not raw_rooms:
                break
            for raw in raw_rooms:
                room = Room.parse(raw)
                if room is not None and room.room_id not in seen:
                    seen[room.room_id] = room
            if len(raw_rooms) < int(self.cfg.scan.page_size):
                break

        rooms = [room for room in seen.values() if self.filter.accept(room)]
        rooms.sort(key=self.filter.score, reverse=True)
        return rooms[: max(1, int(self.cfg.scan.max_candidates))]


class RoomRunner:
    """Scan -> pick -> join -> dwell -> leave, forever."""

    def __init__(self, adapter: Adapter, cfg: Config, state: State) -> None:
        self.adapter = adapter
        self.cfg = cfg
        self.state = state
        self.scanner = RoomScanner(adapter, cfg)

    async def loop(self) -> None:
        while True:
            await self.cycle()
            await asyncio.sleep(self.cfg.scan.interval_seconds)

    async def cycle(self) -> None:
        rooms = await self.scanner.scan()
        log_ev(
            log,
            "info",
            "rooms scanned",
            total=len(rooms),
            top=[f"{r.name}({r.users})" for r in rooms[:3]],
        )

        for room in rooms:
            if self.state.on_cooldown(room.room_id, self.cfg.join.room_cooldown_seconds):
                log_ev(log, "debug", "room on cooldown, skipping", room_id=room.room_id)
                continue
            if await self._try_join(room):
                await self._dwell(room)
                return

        log_ev(log, "info", "no joinable room this cycle")

    async def _try_join(self, room: Room) -> bool:
        attempts = max(1, int(self.cfg.join.join_attempts))
        for attempt in range(1, attempts + 1):
            try:
                await self.adapter.join_room(room.room_id)
            except JoinDenied as exc:
                log_ev(log, "warning", "join denied", room_id=room.room_id, code=exc.code, reason=exc.message)
                self.state.set_cooldown(room.room_id, self.cfg.join.room_cooldown_seconds)
                return False
            except ConnectionClosed:
                raise
            except Exception as exc:  # noqa: BLE001 — timeout or transport hiccup, retry
                log_ev(log, "warning", "join attempt failed", room_id=room.room_id, attempt=attempt, err=exc)
                if attempt < attempts:
                    await asyncio.sleep(self.cfg.join.retry_delay_seconds)
                continue

            log_ev(
                log,
                "info",
                "joined room",
                room_id=room.room_id,
                name=room.name,
                users=room.users,
                attempt=attempt,
            )
            self.state.mark_joined(room.room_id, room.name)
            return True

        self.state.set_cooldown(room.room_id, self.cfg.join.room_cooldown_seconds)
        return False

    async def _dwell(self, room: Room) -> None:
        log_ev(log, "info", "staying in room", room_id=room.room_id, seconds=self.cfg.join.dwell_seconds)
        await asyncio.sleep(self.cfg.join.dwell_seconds)
        if self.cfg.join.leave_before_next:
            try:
                await self.adapter.leave_room(room.room_id)
                log_ev(log, "info", "left room", room_id=room.room_id)
            except Exception as exc:  # noqa: BLE001 — leaving is best effort
                log_ev(log, "warning", "leave failed", room_id=room.room_id, err=exc)
            if self.cfg.join.rotate_rooms:
                self.state.set_cooldown(room.room_id, self.cfg.join.room_cooldown_seconds)
