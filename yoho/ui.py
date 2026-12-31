"""Interactive terminal panel ("الصندوق") for the YoHo room bot.

Run it with:

    python3 -m yoho.main --ui -c config.json
    # or
    python3 -m yoho.ui -c config.json

Everything the panel does maps to a normal bot action (start / stop / scan once),
so it stays a thin wrapper around the same Bot / RoomScanner code paths.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import threading
import time
import unicodedata
from collections import deque
from pathlib import Path
from typing import Any, Iterable

from . import __version__
from .adapter import DirectAdapter, ProtocolMap
from .bot import Bot
from .boxes import BoxRunner, OpenResult
from .config import Config, load_config
from .logging_setup import TextFormatter, setup_logging
from .rooms import Room, RoomScanner
from .state import State

CLEAR = "\033[2J\033[H"

MENU = [
    ("1", "تشغيل البوت"),
    ("2", "إيقاف البوت"),
    ("3", "سكان الغرف (مرة واحدة)"),
    ("4", "تحديث الحالة"),
    ("5", "آخر اللوجز"),
    ("6", "تعديل إعدادات سريعة"),
    ("7", "فتح الصناديق (مرة واحدة)"),
    ("0", "خروج"),
]

SETTINGS_MENU = [
    ("1", "app_version  (نسخة تطبيق YoHo)"),
    ("2", "dwell_seconds  (مدة القعدة في الغرفة)"),
    ("3", "scan.interval_seconds  (كل كام ثانية يسكان)"),
    ("4", "join_attempts  (عدد محاولات الدخول)"),
    ("5", "host  (عنوان السيرفر)"),
    ("6", "port  (بورت السيرفر)"),
    ("7", "account  (رقم الحساب)"),
    ("8", "password  (كلمة السر)"),
    ("9", "boxes.enabled  (فتح الصناديق تلقائي 0/1)"),
    ("10", "boxes.interval_seconds  (كل كام ثانية يفتح الصناديق)"),
    ("11", "boxes.max_per_cycle  (أقصى عدد صناديق في الدورة)"),
    ("0", "رجوع"),
]

# --------------------------------------------------------------------- drawing


def _dw(text: str) -> int:
    """Rough display width that survives Arabic + CJK text."""
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _dw(text))


def _center(text: str, width: int) -> str:
    return " " * max(0, (width - _dw(text)) // 2) + text


def box(title: str, lines: Iterable[str], min_width: int = 44) -> str:
    """Draw a double-line box around `lines`."""
    body = [str(line) for line in lines]
    inner = max([min_width, _dw(title) + 2, *(_dw(line) + 2 for line in body)])
    out = ["╔" + "═" * (inner + 2) + "╗"]
    out.append("║ " + _pad(_center(title, inner), inner) + " ║")
    out.append("╠" + "═" * (inner + 2) + "╣")
    for line in body:
        out.append("║ " + _pad(line, inner) + " ║")
    out.append("╚" + "═" * (inner + 2) + "╝")
    return "\n".join(out)


def _fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


# ----------------------------------------------------------------------- logs


class RingHandler(logging.Handler):
    """Keeps the last N formatted log lines in memory for the panel."""

    def __init__(self, buffer: deque[str]) -> None:
        super().__init__()
        self.buffer = buffer
        self.setFormatter(TextFormatter())

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.buffer.append(self.format(record))
        except Exception:  # noqa: BLE001 — logging must never break the UI
            pass


# ---------------------------------------------------------------------- panel


class Panel:
    def __init__(self, config_path: str, cfg: Config | None = None) -> None:
        self.config_path = config_path
        self.cfg = cfg or load_config(config_path)
        self.logs: deque[str] = deque(maxlen=200)

        self.thread: threading.Thread | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.stop_ev: asyncio.Event | None = None
        self.started_at: float | None = None
        self.running = False
        self._scan_rooms: list[Room] | None = None

        self.ring = RingHandler(self.logs)
        logging.getLogger().addHandler(self.ring)

    # ------------------------------------------------------------ lifecycle
    def start(self) -> bool:
        if self.running and self.thread and self.thread.is_alive():
            return False
        self.logs.clear()
        self.started_at = time.time()
        self.running = True
        self.thread = threading.Thread(target=self._bot_thread, name="yoho-bot", daemon=True)
        self.thread.start()
        return True

    def _bot_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        stop_ev = asyncio.Event()
        self.loop = loop
        self.stop_ev = stop_ev
        try:
            loop.run_until_complete(Bot(self.cfg).run(stop_ev))
        except Exception as exc:  # noqa: BLE001 — surface it in the log buffer
            logging.getLogger("yoho.ui").error("bot crashed: %s", exc)
        finally:
            self.running = False
            self.loop = None
            self.stop_ev = None
            try:
                loop.close()
            except Exception:  # noqa: BLE001
                pass

    def stop(self, timeout: float = 8.0) -> bool:
        loop, stop_ev = self.loop, self.stop_ev
        if loop is not None and stop_ev is not None:
            try:
                loop.call_soon_threadsafe(stop_ev.set)
            except RuntimeError:
                pass
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=timeout)
        self.running = bool(self.thread and self.thread.is_alive())
        return not self.running

    # ------------------------------------------------------------- actions
    def scan_once(self) -> list[Room]:
        adapter = DirectAdapter(self.cfg, ProtocolMap.load(self.cfg.protocol_map))

        async def runner() -> list[Room]:
            await adapter.open()
            try:
                await adapter.handshake()
                await adapter.login()
                return await RoomScanner(adapter, self.cfg).scan()
            finally:
                await adapter.close()

        rooms = asyncio.run(runner())
        self._scan_rooms = rooms
        return rooms

    def open_boxes_once(self) -> list[OpenResult]:
        adapter = DirectAdapter(self.cfg, ProtocolMap.load(self.cfg.protocol_map))

        async def runner() -> list[OpenResult]:
            await adapter.open()
            try:
                await adapter.handshake()
                await adapter.login()
                return await BoxRunner(adapter, self.cfg, State(self.cfg.state_file)).cycle()
            finally:
                await adapter.close()

        return asyncio.run(runner())

    def last_event(self) -> str:
        if not self.logs:
            return "—"
        line = self.logs[-1].strip()
        # drop the leading "2026-.. ..:..:..  INFO  yoho.bot   " prefix for readability
        parts = line.split(None, 4)
        if len(parts) == 5 and parts[0].count("-") == 2:
            return parts[4][:80]
        return line[:80]

    def set_value(self, path: tuple[str, ...], value: Any) -> None:
        file = Path(self.config_path)
        raw = json.loads(file.read_text(encoding="utf-8"))
        node = raw
        for key in path[:-1]:
            node = node.setdefault(key, {})
        node[path[-1]] = value
        file.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        self.cfg = load_config(self.config_path)

    # ------------------------------------------------------------ rendering
    def render(self) -> str:
        uptime = _fmt_duration(time.time() - self.started_at) if self.running and self.started_at else "—"
        state = "شغّال" if self.running else "متوقف"
        auth = self.cfg.auth
        if (auth.mode or "token").lower() == "password":
            auth_text = f"password ({auth.account or '—'})"
        else:
            auth_text = f"token ({'موجود' if auth.token else 'فاضي'})"
        boxes_text = (
            f"شغّال — كل {self.cfg.boxes.interval_seconds}s"
            if self.cfg.boxes.enabled
            else "متوقف"
        )
        lines = [
            f"الإصدار {__version__}  |  app_version {auth.app_version}",
            f"السيرفر  {self.cfg.endpoint.host}:{self.cfg.endpoint.port}  (TLS={self.cfg.endpoint.tls})",
            f"اللوجين  {auth_text}",
            f"الحالة  {state}   |   مدة التشغيل  {uptime}",
            f"آخر حدث  {self.last_event()}",
            f"القعدة {self.cfg.join.dwell_seconds}s  |  سكان كل {self.cfg.scan.interval_seconds}s",
            f"الصناديق  {boxes_text}",
        ]
        return box("YoHo Room Bot — الصندوق", lines)

    def render_menu(self) -> str:
        return box("الأوامر", [f"[{key}]  {label}" for key, label in MENU], min_width=44)

    # ------------------------------------------------------------ main loop
    def _ask(self, prompt: str) -> str:
        try:
            return input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            return "0"

    def _pause(self) -> None:
        try:
            input("\nEnter للرجوع ...")
        except (EOFError, KeyboardInterrupt):
            pass

    def run(self) -> int:
        while True:
            print(CLEAR + self.render(), flush=True)
            print(self.render_menu(), flush=True)
            choice = self._ask("اختر رقم: ")

            if choice == "1":
                if self.start():
                    print("✅ البوت اشتغل.")
                else:
                    print("البوت شغال بالفعل.")
                time.sleep(1.0)

            elif choice == "2":
                if self.running:
                    print("⏳ جاري الإيقاف ...")
                    if self.stop():
                        print("⏹ اتوقف.")
                    else:
                        print("⚠️ لسه بيقفل، جرّب تاني.")
                else:
                    print("البوت متوقف بالفعل.")
                time.sleep(1.0)

            elif choice == "3":
                print("🔎 جاري السكان ...")
                try:
                    rooms = self.scan_once()
                except Exception as exc:  # noqa: BLE001
                    print(f"فشل السكان: {exc}")
                else:
                    rows = [
                        f"{r.room_id} | {r.name[:26]} | {r.users} 👤"
                        for r in rooms[:25]
                    ] or ["مفيش غرف مطابقة للفلاتر"]
                    print(box(f"الغرف ({len(rooms)})", rows))
                self._pause()

            elif choice == "4":
                continue

            elif choice == "5":
                tail = list(self.logs)[-20:] or ["لا يوجد لوج بعد"]
                print(box("آخر اللوجز", tail))
                self._pause()

            elif choice == "6":
                self._settings_menu()

            elif choice == "7":
                print("📦 جاري فحص الصناديق وفتحها ...")
                try:
                    results = self.open_boxes_once()
                except Exception as exc:  # noqa: BLE001
                    print(f"فشل فتح الصناديق: {exc}")
                else:
                    rows = [
                        f"{r.box.box_id} | {r.box.label[:26]} | x{r.count} | {r.summary[:40]}"
                        for r in results
                    ] or ["مفيش صناديق مفتوحة — يا إما مفيش صناديق، يا إما مقفولة، أو الـ opcodes محتاجة كابتشر"]
                    print(box(f"الصناديق ({len(results)})", rows))
                self._pause()

            elif choice == "0":
                if self.running:
                    print("⏳ بوقف البوت قبل الخروج ...")
                    self.stop()
                print("سلام 👋")
                return 0

            else:
                print("رقم غير معروف.")
                time.sleep(0.8)

    def _settings_menu(self) -> None:
        while True:
            print(CLEAR + self.render(), flush=True)
            print(box("تعديل إعدادات سريعة", [f"[{k}]  {v}" for k, v in SETTINGS_MENU]), flush=True)
            choice = self._ask("اختر رقم: ")
            if choice in ("0", "", "q"):
                return
            try:
                if choice == "1":
                    value = self._ask(f"app_version [{self.cfg.auth.app_version}]: ")
                    if value:
                        self.set_value(("auth", "app_version"), value)
                elif choice == "2":
                    value = self._ask(f"dwell_seconds [{self.cfg.join.dwell_seconds}]: ")
                    if value:
                        self.set_value(("join", "dwell_seconds"), float(value))
                elif choice == "3":
                    value = self._ask(f"scan.interval_seconds [{self.cfg.scan.interval_seconds}]: ")
                    if value:
                        self.set_value(("scan", "interval_seconds"), float(value))
                elif choice == "4":
                    value = self._ask(f"join_attempts [{self.cfg.join.join_attempts}]: ")
                    if value:
                        self.set_value(("join", "join_attempts"), int(value))
                elif choice == "5":
                    value = self._ask(f"host [{self.cfg.endpoint.host}]: ")
                    if value:
                        self.set_value(("endpoint", "host"), value)
                elif choice == "6":
                    value = self._ask(f"port [{self.cfg.endpoint.port}]: ")
                    if value:
                        self.set_value(("endpoint", "port"), int(value))
                elif choice == "7":
                    value = self._ask(f"account [{self.cfg.auth.account}]: ")
                    if value:
                        self.set_value(("auth", "account"), value)
                        if (self.cfg.auth.mode or "").lower() != "password":
                            self.set_value(("auth", "mode"), "password")
                elif choice == "8":
                    value = self._ask("password [********]: ")
                    if value:
                        self.set_value(("auth", "password"), value)
                        if (self.cfg.auth.mode or "").lower() != "password":
                            self.set_value(("auth", "mode"), "password")
                elif choice == "9":
                    current = "1" if self.cfg.boxes.enabled else "0"
                    value = self._ask(f"boxes.enabled [{current}] (1/0): ")
                    if value:
                        self.set_value(("boxes", "enabled"), value in ("1", "true", "True", "yes", "نعم"))
                elif choice == "10":
                    value = self._ask(f"boxes.interval_seconds [{self.cfg.boxes.interval_seconds}]: ")
                    if value:
                        self.set_value(("boxes", "interval_seconds"), float(value))
                elif choice == "11":
                    value = self._ask(f"boxes.max_per_cycle [{self.cfg.boxes.max_per_cycle}]: ")
                    if value:
                        self.set_value(("boxes", "max_per_cycle"), int(value))
                else:
                    continue
            except ValueError as exc:
                print(f"قيمة غير صالحة: {exc}")
                self._pause()
            else:
                print("✅ اتحفظ في config.json")
                time.sleep(0.8)


# ------------------------------------------------------------------- entry point


def run_panel(config_path: str, cfg: Config | None = None) -> int:
    cfg = cfg or load_config(config_path)
    setup_logging(cfg.log)
    # keep the terminal clean: the panel shows the log buffer itself
    root = logging.getLogger()
    for handler in list(root.handlers):
        if isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler):
            root.removeHandler(handler)
    return Panel(config_path, cfg).run()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="yoho-ui", description="YoHo room bot — interactive panel (الصندوق)")
    parser.add_argument("-c", "--config", default="config.json", help="path to the JSON config")
    parser.add_argument("--app-version", help="override auth.app_version from config")
    parser.add_argument("--log-level", help="override log level")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config(args.config)
    if args.app_version:
        cfg.auth.app_version = args.app_version
    if args.log_level:
        cfg.log.level = args.log_level
    return run_panel(args.config, cfg)


if __name__ == "__main__":
    raise SystemExit(main())
