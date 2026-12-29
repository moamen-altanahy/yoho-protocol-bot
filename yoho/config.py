"""Configuration model + JSON loader."""

from __future__ import annotations

import dataclasses
import json
import typing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Endpoint:
    host: str = "127.0.0.1"
    port: int = 9000
    tls: bool = False
    tls_verify: bool = False
    connect_timeout: float = 10.0


@dataclass
class AuthConfig:
    device_id: str = ""
    token: str = ""
    app_version: str = "PUT-YOUR-APP-VERSION"
    channel: str = ""


@dataclass
class ScanConfig:
    interval_seconds: float = 60.0
    pages: int = 3
    page_size: int = 50
    min_users: int = 5
    max_users: int = 5000
    keywords: list[str] = field(default_factory=list)
    exclude_keywords: list[str] = field(default_factory=list)
    language: str = ""
    skip_locked: bool = True
    max_candidates: int = 10


@dataclass
class JoinConfig:
    join_attempts: int = 3
    retry_delay_seconds: float = 5.0
    dwell_seconds: float = 120.0
    leave_before_next: bool = True
    rotate_rooms: bool = True
    room_cooldown_seconds: float = 600.0


@dataclass
class ReconnectConfig:
    base_delay: float = 1.0
    max_delay: float = 60.0
    factor: float = 2.0
    jitter: float = 0.3
    max_attempts: int = 0  # 0 = retry forever


@dataclass
class HeartbeatConfig:
    interval_seconds: float = 20.0
    timeout_seconds: float = 10.0
    max_missed: int = 3


@dataclass
class LogConfig:
    level: str = "INFO"
    file: str = "logs/yoho-bot.log"
    json: bool = False
    max_bytes: int = 5 * 1024 * 1024
    backups: int = 3


@dataclass
class Config:
    adapter: str = "direct"
    endpoint: Endpoint = field(default_factory=Endpoint)
    auth: AuthConfig = field(default_factory=AuthConfig)
    scan: ScanConfig = field(default_factory=ScanConfig)
    join: JoinConfig = field(default_factory=JoinConfig)
    reconnect: ReconnectConfig = field(default_factory=ReconnectConfig)
    heartbeat: HeartbeatConfig = field(default_factory=HeartbeatConfig)
    log: LogConfig = field(default_factory=LogConfig)
    protocol_map: str = "protocol_map.json"
    state_file: str = "state.json"
    request_timeout_seconds: float = 15.0


def _build(cls: type, data: Any):
    data = data if isinstance(data, dict) else {}
    hints = typing.get_type_hints(cls)
    kwargs: dict[str, Any] = {}
    for f in dataclasses.fields(cls):
        if f.name not in data:
            continue
        value = data[f.name]
        hint = hints.get(f.name)
        if isinstance(hint, type) and dataclasses.is_dataclass(hint):
            kwargs[f.name] = _build(hint, value)
        else:
            kwargs[f.name] = value
    return cls(**kwargs)


def load_config(path: str | Path) -> Config:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"config file not found: {p}")
    raw = json.loads(p.read_text(encoding="utf-8"))
    return _build(Config, raw)
