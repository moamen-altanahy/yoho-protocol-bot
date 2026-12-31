"""Boxes / chests (الصناديق): scan the player's boxes, open them, log rewards.

Everything is data-driven through ``protocol_map.json``:
``opcodes.box_list`` / ``opcodes.box_open`` and the matching field names.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from .adapter import Adapter
from .config import BoxConfig, Config
from .errors import BoxDenied, ConnectionClosed
from .logging_setup import log_ev
from .state import State

log = logging.getLogger("yoho.boxes")


def _pick(data: dict[str, Any], keys: tuple[str, ...], default: Any = None) -> Any:
    for key in keys:
        if key in data and data[key] not in (None, ""):
            return data[key]
    return default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass
class Box:
    box_id: str
    box_type: str = ""
    name: str = ""
    count: int = 0
    cost: int = 0
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> "Box | None":
        box_id = str(_pick(raw, ("boxId", "box_id", "id", "bid"), "") or "").strip()
        if not box_id:
            return None
        box_type = str(_pick(raw, ("boxType", "box_type", "type", "kind"), "") or "")
        name = str(_pick(raw, ("boxName", "box_name", "name", "title"), box_type or box_id))
        count = _to_int(_pick(raw, ("count", "num", "quantity", "left", "remain", "stock"), 1), 1)
        cost = _to_int(_pick(raw, ("cost", "price", "needCoin", "needDiamond", "fee"), 0), 0)
        return cls(box_id=box_id, box_type=box_type, name=name, count=count, cost=cost, raw=raw)

    @property
    def label(self) -> str:
        return self.name or self.box_type or self.box_id


@dataclass
class OpenResult:
    box: Box
    body: dict[str, Any]
    count: int
    rewards: list[dict[str, Any]] = field(default_factory=list)

    @property
    def summary(self) -> str:
        parts = []
        for item in self.rewards:
            parts.append(f"{item.get('name', '?')} x{item.get('count', 1)}")
        return ", ".join(parts) if parts else "-"


def extract_rewards(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Pull the reward list out of an open-box reply, whatever the key is called."""
    raw: Any = None
    for key in ("rewards", "reward", "items", "drops", "awards", "prize", "result", "results"):
        value = body.get(key)
        if isinstance(value, (list, dict)) and value:
            raw = value
            break
    if raw is None:
        nested = body.get("data")
        if isinstance(nested, dict):
            return extract_rewards(nested)
        return []
    if isinstance(raw, dict):
        raw = [raw]
    rewards: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            rewards.append({"name": str(item), "count": 1})
            continue
        name = str(_pick(item, ("rewardName", "name", "title", "itemName", "giftName", "label"), "") or "")
        if not name:
            name = str(_pick(item, ("rewardId", "itemId", "id", "giftId", "type"), "reward"))
        count = _to_int(_pick(item, ("rewardCount", "count", "num", "quantity", "amount"), 1), 1)
        rewards.append({"name": name, "count": count, "raw": item})
    return rewards


class BoxFilter:
    def __init__(self, cfg: BoxConfig) -> None:
        self.cfg = cfg

    def accept(self, box: Box) -> bool:
        if box.count < int(self.cfg.min_count):
            return False
        blob = f"{box.name} {box.box_type}".lower()
        if self.cfg.only_types and not any(word.lower() in blob for word in self.cfg.only_types):
            return False
        if self.cfg.skip_types and any(word.lower() in blob for word in self.cfg.skip_types):
            return False
        return True


class BoxScanner:
    def __init__(self, adapter: Adapter, cfg: Config) -> None:
        self.adapter = adapter
        self.cfg = cfg
        self.filter = BoxFilter(cfg.boxes)

    async def scan(self) -> list[Box]:
        seen: dict[str, Box] = {}
        pages = max(1, int(self.cfg.boxes.pages))
        page_size = max(1, int(self.cfg.boxes.page_size))
        for page in range(1, pages + 1):
            raw_boxes = await self.adapter.list_boxes(page, page_size)
            if not raw_boxes:
                break
            for raw in raw_boxes:
                box = Box.parse(raw)
                if box is not None and box.box_id not in seen:
                    seen[box.box_id] = box
            if len(raw_boxes) < page_size:
                break
        return [box for box in seen.values() if self.filter.accept(box)]


class BoxRunner:
    """Scan -> open -> record rewards, forever (or one cycle at a time)."""

    def __init__(self, adapter: Adapter, cfg: Config, state: State) -> None:
        self.adapter = adapter
        self.cfg = cfg
        self.state = state
        self.scanner = BoxScanner(adapter, cfg)

    async def loop(self) -> None:
        while True:
            try:
                await self.cycle()
            except asyncio.CancelledError:
                raise
            except ConnectionClosed:
                raise
            except Exception as exc:  # noqa: BLE001 — boxing must not kill the session
                log_ev(log, "warning", "box cycle failed", err=exc)
            await asyncio.sleep(self.cfg.boxes.interval_seconds)

    def _cooldown_key(self, box: Box) -> str:
        return f"box:{box.box_id}"

    async def cycle(self) -> list[OpenResult]:
        boxes = await self.scanner.scan()
        if not boxes:
            log_ev(log, "debug", "no boxes to open")
            return []

        log_ev(
            log,
            "info",
            "boxes scanned",
            total=len(boxes),
            top=[f"{b.label}({b.count})" for b in boxes[:3]],
        )

        results: list[OpenResult] = []
        max_opens = max(1, int(self.cfg.boxes.max_per_cycle))
        for box in boxes:
            if len(results) >= max_opens:
                break
            if self.state.on_cooldown(self._cooldown_key(box), self.cfg.boxes.cooldown_seconds):
                log_ev(log, "debug", "box on cooldown, skipping", box_id=box.box_id)
                continue
            result = await self._open_one(box)
            if result is not None:
                results.append(result)

        if not results:
            log_ev(log, "info", "no box opened this cycle")
        return results

    async def _open_one(self, box: Box) -> OpenResult | None:
        attempts = max(1, int(self.cfg.boxes.open_attempts))
        count = max(1, int(self.cfg.boxes.open_count))
        for attempt in range(1, attempts + 1):
            try:
                body = await self.adapter.open_box(box.box_id, count=count, box_type=box.box_type)
            except BoxDenied as exc:
                log_ev(
                    log,
                    "warning",
                    "box open denied",
                    box_id=box.box_id,
                    box=box.label,
                    code=exc.code,
                    reason=exc.message,
                )
                self.state.set_cooldown(self._cooldown_key(box), self.cfg.boxes.cooldown_seconds)
                return None
            except ConnectionClosed:
                raise
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — timeout / transport hiccup, retry
                log_ev(log, "warning", "box open attempt failed", box_id=box.box_id, attempt=attempt, err=exc)
                if attempt < attempts:
                    await asyncio.sleep(self.cfg.boxes.retry_delay_seconds)
                continue

            rewards = extract_rewards(body)
            result = OpenResult(box=box, body=body, count=count, rewards=rewards)
            self.state.record_box_open(box.box_id, box.label, count, rewards)

            log_ev(
                log,
                "info",
                "box opened",
                box_id=box.box_id,
                box=box.label,
                count=count,
                rewards=result.summary,
                balance=body.get("balance"),
            )
            return result

        self.state.set_cooldown(self._cooldown_key(box), self.cfg.boxes.cooldown_seconds)
        return None
