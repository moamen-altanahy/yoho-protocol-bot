"""Configuration model, JSON loader, and environment overrides.

Three layers, each one overriding the one before it:

1. the defaults in the dataclasses below,
2. ``config.json`` (optional when the environment carries the endpoint),
3. the environment: a ``.env`` file, then the real environment on top of it.

The environment is what a server deployment uses, so a password or a token never
has to sit in a file that gets committed by accident.
"""

from __future__ import annotations

import dataclasses
import json
import os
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
    # "token"  -> login with auth.token
    # "password" -> login with auth.account + auth.password (no token needed)
    mode: str = "token"
    account: str = ""
    password: str = ""
    device_id: str = ""
    token: str = ""
    app_version: str = "PUT-YOUR-APP-VERSION"
    channel: str = ""
    # remember the session token returned by a password login (used on reconnect)
    cache_token: bool = True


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
class BoxConfig:
    """Opening boxes / chests (الصناديق) automatically."""

    enabled: bool = True
    interval_seconds: float = 300.0
    pages: int = 1
    page_size: int = 50
    max_per_cycle: int = 10
    open_count: int = 1
    only_types: list[str] = field(default_factory=list)
    skip_types: list[str] = field(default_factory=list)
    min_count: int = 1
    open_attempts: int = 2
    retry_delay_seconds: float = 3.0
    cooldown_seconds: float = 600.0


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
    boxes: BoxConfig = field(default_factory=BoxConfig)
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


# --------------------------------------------------------------- environment

ENV_PREFIX = "YOHO_"
DEFAULT_ENV_FILE = ".env"

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def parse_bool(value: Any, name: str) -> bool:
    """Read a boolean the way a person writes one in a .env file."""
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise ValueError(f"{name} must be one of 1/0, true/false, yes/no, on/off (got {value!r})")


def parse_int(value: Any, name: str) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a whole number (got {value!r})") from exc


def parse_float(value: Any, name: str) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number (got {value!r})") from exc


def read_env_file(path: str | Path) -> dict[str, str]:
    """Read a .env file: KEY=VALUE lines, # comments, optional quotes, optional `export`.

    A missing file is not an error: it just means this layer is empty.
    """
    p = Path(path)
    if not p.exists() or not p.is_file():
        return {}
    values: dict[str, str] = {}
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        elif value.startswith("#"):
            value = ""
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if key:
            values[key] = value
    return values


def apply_env(cfg: Config, environ: dict[str, str] | None = None) -> Config:
    """Override the config from YOHO_* variables. Returns the same object, changed."""
    env = os.environ if environ is None else environ

    def get(name: str) -> str | None:
        value = env.get(ENV_PREFIX + name)
        if value is None:
            return None
        value = value.strip()
        return value or None

    def has(name: str) -> bool:
        return get(name) is not None

    # endpoint
    if has("HOST"):
        cfg.endpoint.host = get("HOST")
    if has("PORT"):
        cfg.endpoint.port = parse_int(get("PORT"), "YOHO_PORT")
    if has("TLS"):
        cfg.endpoint.tls = parse_bool(get("TLS"), "YOHO_TLS")
    if has("TLS_VERIFY"):
        cfg.endpoint.tls_verify = parse_bool(get("TLS_VERIFY"), "YOHO_TLS_VERIFY")
    if has("CONNECT_TIMEOUT"):
        cfg.endpoint.connect_timeout = parse_float(get("CONNECT_TIMEOUT"), "YOHO_CONNECT_TIMEOUT")

    # login
    if has("AUTH_MODE"):
        mode = get("AUTH_MODE").lower()
        if mode not in ("token", "password", "auto"):
            raise ValueError(f"YOHO_AUTH_MODE must be token, password or auto (got {mode!r})")
        cfg.auth.mode = mode
    if has("ACCOUNT"):
        cfg.auth.account = get("ACCOUNT")
    if has("PASSWORD"):
        cfg.auth.password = get("PASSWORD")
    if has("TOKEN"):
        cfg.auth.token = get("TOKEN")
    if has("DEVICE_ID"):
        cfg.auth.device_id = get("DEVICE_ID")
    if has("APP_VERSION"):
        cfg.auth.app_version = get("APP_VERSION")
    if has("CHANNEL"):
        cfg.auth.channel = get("CHANNEL")
    if has("CACHE_TOKEN"):
        cfg.auth.cache_token = parse_bool(get("CACHE_TOKEN"), "YOHO_CACHE_TOKEN")

    # files
    if has("PROTOCOL_MAP"):
        cfg.protocol_map = get("PROTOCOL_MAP")
    if has("STATE_FILE"):
        cfg.state_file = get("STATE_FILE")

    # logging
    if has("LOG_LEVEL"):
        cfg.log.level = get("LOG_LEVEL").upper()
    if has("LOG_FILE"):
        cfg.log.file = get("LOG_FILE")
    if has("LOG_JSON"):
        cfg.log.json = parse_bool(get("LOG_JSON"), "YOHO_LOG_JSON")

    # the two loops a deployment usually wants to tune
    if has("SCAN_INTERVAL"):
        cfg.scan.interval_seconds = parse_float(get("SCAN_INTERVAL"), "YOHO_SCAN_INTERVAL")
    if has("DWELL_SECONDS"):
        cfg.join.dwell_seconds = parse_float(get("DWELL_SECONDS"), "YOHO_DWELL_SECONDS")
    if has("BOXES_ENABLED"):
        cfg.boxes.enabled = parse_bool(get("BOXES_ENABLED"), "YOHO_BOXES_ENABLED")
    if has("BOXES_INTERVAL"):
        cfg.boxes.interval_seconds = parse_float(get("BOXES_INTERVAL"), "YOHO_BOXES_INTERVAL")
    return cfg


def load_config(
    path: str | Path = "config.json",
    *,
    environ: dict[str, str] | None = None,
) -> Config:
    """Defaults, then the JSON file if it exists, then .env, then the environment.

    The file may be left out entirely when the environment names the endpoint,
    which is how a server runs it: the secrets live in the environment, not in a
    file inside the repository.
    """
    env = dict(os.environ if environ is None else environ)
    env_file = env.get(ENV_PREFIX + "ENV_FILE") or DEFAULT_ENV_FILE
    layers = {**read_env_file(env_file), **env}

    p = Path(path)
    if p.exists():
        raw = json.loads(p.read_text(encoding="utf-8"))
        cfg = _build(Config, raw)
    elif layers.get(ENV_PREFIX + "HOST"):
        cfg = Config()
    else:
        raise FileNotFoundError(f"config file not found: {p} (or set YOHO_HOST in the environment)")
    return apply_env(cfg, layers)
