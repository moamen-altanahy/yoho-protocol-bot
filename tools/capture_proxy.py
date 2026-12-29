#!/usr/bin/env python3
"""Local relay proxy that captures YoHo protocol traffic into capture.jsonl.

It listens on 127.0.0.1:8888 (configurable), forwards every connection to the
real server, and records both directions:

  * if the bytes match the project framing (2-byte magic + 1-byte version +
    flags + u16 opcode + u32 seq + u32 length, see yoho/frames.py) each frame
    is written as a decoded record (opcode / seq / JSON payload),
  * if they do not, the raw chunks are written instead (hex + base64) so an
    encrypted or different protocol is still captured.

No third-party dependencies. Works on plain TCP and, with a certificate, on
TLS too.

Examples
--------
    # plain relay:  device -> 127.0.0.1:8888 -> real.server:12345
    python3 tools/capture_proxy.py \
        --listen 127.0.0.1:8888 --target real.server:12345 \
        --out capture.jsonl

    # upstream is TLS, client speaks plain to us (e.g. adb reverse + iptables)
    python3 tools/capture_proxy.py --listen 127.0.0.1:8888 \
        --target real.server:443 --upstream-tls --out capture.jsonl

    # terminate TLS on our side as well (needs cert + key; client must trust it)
    python3 tools/capture_proxy.py --listen 0.0.0.0:8888 \
        --target real.server:443 --upstream-tls \
        --listen-tls --tls-cert ca.pem --tls-key ca.key --out capture.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import ssl
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import capture_common as cc  # noqa: E402
from yoho.frames import FrameCodec  # noqa: E402


def split_hostport(value: str) -> tuple[str, int]:
    if value.startswith("["):  # [::1]:8888
        host, _, rest = value[1:].partition("]")
        port = rest.lstrip(":")
        return host, int(port)
    host, sep, port = value.rpartition(":")
    if not sep:
        raise argparse.ArgumentTypeError(f"expected host:port, got {value!r}")
    return host, int(port)


class CaptureProxy:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.listen_host, self.listen_port = split_hostport(args.listen)
        self.target_host, self.target_port = split_hostport(args.target)
        self.codec = FrameCodec(bytes.fromhex(args.magic), args.version)
        self.sink = cc.JsonlSink(args.out)
        self._conns = itertools.count(1)
        self._quiet = args.quiet
        self._decode = not args.no_decode

    # ------------------------------------------------------------------ ssl
    def _listen_ssl(self) -> ssl.SSLContext | None:
        if not self.args.listen_tls:
            return None
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.args.tls_cert, self.args.tls_key)
        return ctx

    def _upstream_ssl(self) -> ssl.SSLContext | None:
        if not self.args.upstream_tls:
            return None
        ctx = ssl.create_default_context()
        if not self.args.verify_upstream:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    # ------------------------------------------------------------------ run
    async def run(self) -> None:
        server = await asyncio.start_server(
            self._on_client,
            self.listen_host,
            self.listen_port,
            ssl=self._listen_ssl(),
        )
        addrs = ", ".join(str(sock.getsockname()) for sock in (server.sockets or []))
        print(f"[capture_proxy] listening on {addrs}", flush=True)
        print(
            f"[capture_proxy] forwarding to "
            f"{self.target_host}:{self.target_port}"
            f"{' (TLS)' if self.args.upstream_tls else ''}",
            flush=True,
        )
        print(f"[capture_proxy] writing records to {self.args.out}", flush=True)
        async with server:
            try:
                await server.serve_forever()
            except asyncio.CancelledError:
                pass
            except KeyboardInterrupt:
                pass

    async def _on_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        conn = next(self._conns)
        peer = client_writer.get_extra_info("peername")
        if not self._quiet:
            print(f"[capture_proxy] conn {conn}: client {peer}", flush=True)
        try:
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(
                    self.target_host,
                    self.target_port,
                    ssl=self._upstream_ssl(),
                ),
                timeout=self.args.connect_timeout,
            )
        except (OSError, asyncio.TimeoutError) as exc:
            msg = f"cannot reach {self.target_host}:{self.target_port}: {exc}"
            print(f"[capture_proxy] conn {conn}: {msg}", flush=True)
            self.sink.write(
                cc.raw_record(time.time(), conn, "note", b"", note=msg)
            )
            try:
                client_writer.close()
            except Exception:  # noqa: BLE001
                pass
            return

        splitters = {
            "c2s": cc.Splitter(self.codec, "c2s", conn, decode=self._decode),
            "s2c": cc.Splitter(self.codec, "s2c", conn, decode=self._decode),
        }
        tasks = [
            self._pump(client_reader, up_writer, splitters["c2s"]),
            self._pump(up_reader, client_writer, splitters["s2c"]),
        ]
        await asyncio.gather(*tasks, return_exceptions=True)

        for sp in splitters.values():
            for rec in sp.flush():
                self._emit(rec)
        for w in (client_writer, up_writer):
            try:
                w.close()
            except Exception:  # noqa: BLE001
                pass
        if not self._quiet:
            print(
                f"[capture_proxy] conn {conn} closed "
                f"(c2s frames={splitters['c2s'].frames}, "
                f"s2c frames={splitters['s2c'].frames})",
                flush=True,
            )

    async def _pump(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        splitter: cc.Splitter,
    ) -> None:
        try:
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    return
                for rec in splitter.feed(chunk, time.time()):
                    self._emit(rec)
                if writer.is_closing():
                    return
                writer.write(chunk)
                await writer.drain()
        except (ConnectionError, OSError, asyncio.CancelledError):
            return
        except ssl.SSLError as exc:
            self.sink.write(
                cc.raw_record(
                    time.time(),
                    splitter.conn,
                    "note",
                    b"",
                    note=f"tls error on {splitter.direction}: {exc}",
                )
            )
        finally:
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    def _emit(self, rec: dict) -> None:
        self.sink.write(rec)
        if not self._quiet:
            print(cc.one_line(rec), flush=True)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="capture_proxy.py",
        description="Relay proxy that captures YoHo protocol traffic as JSON Lines",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--listen", default="127.0.0.1:8888", help="listen address host:port")
    p.add_argument("--target", required=True, help="real server host:port")
    p.add_argument("--out", default="capture.jsonl", help="output JSON Lines file")
    p.add_argument("--upstream-tls", action="store_true", help="connect to the target over TLS")
    p.add_argument(
        "--verify-upstream",
        action="store_true",
        help="verify the upstream TLS certificate (default: accept any)",
    )
    p.add_argument(
        "--listen-tls",
        action="store_true",
        help="terminate TLS on the listen side (needs --tls-cert/--tls-key)",
    )
    p.add_argument("--tls-cert", default=None, help="PEM certificate for --listen-tls")
    p.add_argument("--tls-key", default=None, help="PEM private key for --listen-tls")
    p.add_argument("--magic", default="5948", help="frame magic, hex (default from protocol_map)")
    p.add_argument("--version", type=int, default=1, help="frame version byte")
    p.add_argument(
        "--no-decode",
        action="store_true",
        help="store raw chunks only, do not try to split frames",
    )
    p.add_argument("--connect-timeout", type=float, default=10.0)
    p.add_argument("-q", "--quiet", action="store_true", help="do not print each frame")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.listen_tls and (not args.tls_cert or not args.tls_key):
        raise SystemExit("--listen-tls needs --tls-cert and --tls-key")

    proxy = CaptureProxy(args)
    try:
        asyncio.run(proxy.run())
    except KeyboardInterrupt:
        print("\n[capture_proxy] stopped", flush=True)
    finally:
        proxy.sink.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
