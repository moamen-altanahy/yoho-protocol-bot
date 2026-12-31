"""Small persistent state: room cooldowns + join history."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any


class State:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.data: dict[str, Any] = {
            "cooldowns": {},
            "joined": [],
            "last_room": None,
            "boxes": {"opened": 0, "rewards": {}, "history": []},
        }
        self._load()

    # ------------------------------------------------------------------ io
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(loaded, dict):
            return
        self.data.update(loaded)
        self.data.setdefault("cooldowns", {})
        self.data.setdefault("joined", [])
        boxes = self.data.setdefault("boxes", {})
        if isinstance(boxes, dict):
            boxes.setdefault("opened", 0)
            boxes.setdefault("rewards", {})
            boxes.setdefault("history", [])
        self.prune()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    # ------------------------------------------------------------ cooldowns
    def prune(self) -> None:
        now = time.time()
        self.data["cooldowns"] = {
            room_id: until for room_id, until in self.data.get("cooldowns", {}).items() if float(until) > now
        }

    def on_cooldown(self, room_id: str, seconds: float) -> bool:
        until = float(self.data.get("cooldowns", {}).get(room_id, 0))
        return time.time() < until

    def set_cooldown(self, room_id: str, seconds: float) -> None:
        self.data.setdefault("cooldowns", {})[room_id] = time.time() + float(seconds)
        self.save()

    # -------------------------------------------------------------- history
    def mark_joined(self, room_id: str, name: str) -> None:
        entry = {"room_id": room_id, "name": name, "at": time.time()}
        history = self.data.setdefault("joined", [])
        history.insert(0, entry)
        del history[50:]
        self.data["last_room"] = entry
        self.save()

    # ---------------------------------------------------------------- boxes
    def record_box_open(self, box_id: str, name: str, count: int, rewards: list[dict]) -> None:
        boxes = self.data.setdefault("boxes", {"opened": 0, "rewards": {}, "history": []})
        boxes["opened"] = int(boxes.get("opened", 0)) + 1
        totals = boxes.setdefault("rewards", {})
        for item in rewards:
            key = str(item.get("name", "reward"))
            totals[key] = int(totals.get(key, 0)) + int(item.get("count", 1) or 1)
        entry = {
            "box_id": box_id,
            "name": name,
            "count": count,
            "rewards": [{"name": r.get("name", ""), "count": r.get("count", 1)} for r in rewards],
            "at": time.time(),
        }
        history = boxes.setdefault("history", [])
        history.insert(0, entry)
        del history[100:]
        self.save()
