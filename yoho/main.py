"""CLI entry point."""

from __future__ import annotations

import argparse
import asyncio
import os
import signal

from . import __version__
from .adapter import DirectAdapter, ProtocolMap
from .bot import Bot
from .boxes import BoxRunner, OpenResult
from .config import load_config
from .logging_setup import log_ev, setup_logging
from .rooms import RoomScanner
from .state import State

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


def _print_box_results(results: list[OpenResult]) -> None:
    if not results:
        print("no box opened")
        return
    for res in results:
        print(f"{res.box.box_id}\t{res.box.label}\tx{res.count}\t{res.summary}")
    print(f"opened: {len(results)}")


async def _open_boxes_once(cfg) -> int:
    pmap = ProtocolMap.load(cfg.protocol_map)
    adapter = DirectAdapter(cfg, pmap)
    await adapter.open()
    try:
        await adapter.handshake()
        await adapter.login()
        runner = BoxRunner(adapter, cfg, State(cfg.state_file))
        results = await runner.cycle()
        _print_box_results(results)
        return 0
    finally:
        await adapter.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="yoho-bot",
        description="YoHo room bot — direct protocol, no emulator",
    )
    parser.add_argument(
        "-c",
        "--config",
        default=os.environ.get("YOHO_CONFIG", "config.json"),
        help="path to the JSON config (optional when YOHO_HOST is set)",
    )
    parser.add_argument("--log-level", help="override log level (DEBUG/INFO/WARNING/ERROR)")
    parser.add_argument("--app-version", help="override auth.app_version from config (e.g. 1.2.3)")
    parser.add_argument("--account", help="login account / number for password login (overrides config)")
    parser.add_argument("--password", help="login password for password login (overrides config)")
    parser.add_argument("--token", help="login token for token login (overrides config)")
    parser.add_argument(
        "--auth-mode",
        choices=("token", "password", "auto"),
        help="login mode: password (account+password), token, or auto",
    )
    parser.add_argument("--once", action="store_true", help="scan the room list once and exit")
    parser.add_argument("--open-boxes", action="store_true", help="list and open boxes once, then exit")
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
    if args.account is not None:
        cfg.auth.account = args.account
    if args.password is not None:
        cfg.auth.password = args.password
    if args.token is not None:
        cfg.auth.token = args.token
    if args.auth_mode:
        cfg.auth.mode = args.auth_mode

    if args.ui:
        from .ui import run_panel

        return run_panel(args.config, cfg)

    setup_logging(cfg.log)

    if args.once:
        return asyncio.run(_dump_rooms(cfg))

    if args.open_boxes:
        return asyncio.run(_open_boxes_once(cfg))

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
