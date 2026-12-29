"""CLI entry point."""

from __future__ import annotations

import argparse
import asyncio
import signal

from . import __version__
from .adapter import DirectAdapter, ProtocolMap
from .bot import Bot
from .config import load_config
from .logging_setup import log_ev, setup_logging
from .rooms import RoomScanner

import logging

log = logging.getLogger("yoho.main")


async def _dump_rooms(cfg) -> int:
    pmap = ProtocolMap.load(cfg.protocol_map)
    adapter = DirectAdapter(cfg, pmap)
    await adapter.open()
    try:
        await adapter.handshake()
        await adapter.login()
        scanner = RoomScanner(adapter, cfg)
        rooms = await scanner.scan()
        for room in rooms:
            print(f"{room.room_id}\t{room.users}\t{room.name}")
        print(f"total: {len(rooms)}")
        return 0
    finally:
        await adapter.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="yoho-bot",
        description="YoHo room bot — direct protocol, no emulator",
    )
    parser.add_argument("-c", "--config", default="config.json", help="path to the JSON config")
    parser.add_argument("--log-level", help="override log level (DEBUG/INFO/WARNING/ERROR)")
    parser.add_argument("--app-version", help="override auth.app_version from config (e.g. 5.50.0)")
    parser.add_argument("--once", action="store_true", help="scan the room list once and exit")
    parser.add_argument("--ui", action="store_true", help="open the interactive terminal panel (الصندوق)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    cfg = load_config(args.config)
    if args.log_level:
        cfg.log.level = args.log_level
    if args.app_version:
        cfg.auth.app_version = args.app_version

    if args.ui:
        from .ui import run_panel

        return run_panel(args.config, cfg)

    setup_logging(cfg.log)

    if args.once:
        return asyncio.run(_dump_rooms(cfg))

    async def runner() -> int:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:
                pass
        log_ev(log, "info", "starting bot", version=__version__, app_version=cfg.auth.app_version)
        await Bot(cfg).run(stop)
        return 0

    try:
        return asyncio.run(runner())
    except KeyboardInterrupt:
        print("interrupted")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
