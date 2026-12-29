#!/usr/bin/env python3
"""Stand-in server that speaks the same framing/JSON protocol.

It lets you verify the whole bot (connect, scan, join, reconnect) without
touching the real service.

    python3 tools/mock_server.py --port 9000 --drop-every 40
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yoho.frames import HEADER_SIZE, FrameCodec, decode_json, encode_json  # noqa: E402

ADJ = ["Cairo", "Alex", "Giza", "Aswan", "Luxor", "Tanta", "Suez", "Dahab"]
NOUN = ["Night", "Chill", "Music", "Family", "Friends", "Lounge", "Voice", "Chat", "Love"]


def make_rooms(count: int, seed: int) -> list[dict]:
    rng = random.Random(seed)
    rooms = []
    for i in range(count):
        name = f"{rng.choice(ADJ)} {rng.choice(NOUN)} {i:03d}"
        rooms.append(
            {
                "roomId": f"R{i:05d}",
                "name": name,
                "users": rng.randint(0, 900),
                "locked": rng.random() < 0.08,
                "language": rng.choice(["ar", "en"]),
                "tags": rng.sample(["music", "chat", "family", "game", "chill"], k=2),
            }
        )
    return rooms


class MockServer:
    def __init__(self, host: str, port: int, *, drop_every: int = 0, room_count: int = 120) -> None:
        self.host = host
        self.port = port
        self.drop_every = drop_every
        self.rooms = make_rooms(room_count, seed=7)
        self.codec = FrameCodec(b"YH", 1)
        self.connections = 0

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        conn_id = self.connections
        peer = writer.get_extra_info("peername")
        print(f"[mock] conn #{conn_id} from {peer}", flush=True)
        served = 0
        try:
            while True:
                header = await reader.readexactly(HEADER_SIZE)
                flags, opcode, seq, length = self.codec.parse_header(header)
                payload = await reader.readexactly(length) if length else b""
                body = decode_json(payload)
                served += 1

                reply = self._reply(opcode, body, seq)

                if self.drop_every and served % self.drop_every == 0:
                    print(f"[mock] conn #{conn_id}: simulating a drop after {served} frames", flush=True)
                    writer.close()
                    await writer.wait_closed()
                    return

                if reply is not None:
                    ack_opcode, ack_seq, ack_body = reply
                    writer.write(self.codec.encode(ack_opcode, ack_seq, encode_json(ack_body)))
                    await writer.drain()
                    print(f"[mock] conn #{conn_id}: op={opcode} -> ack={ack_opcode} body={ack_body}", flush=True)
        except (asyncio.IncompleteReadError, ConnectionError):
            print(f"[mock] conn #{conn_id} closed", flush=True)
        finally:
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    def _reply(self, opcode: int, body: dict, seq: int):
        if opcode == 16:  # hello
            return 17, seq, {"code": 0, "server": "mock-yoho", "heartbeat": 20}
        if opcode == 32:  # login
            return 33, seq, {"code": 0, "userId": "u-1001", "token": body.get("token", "")}
        if opcode == 48:  # room_list
            page = max(1, int(body.get("page", 1)))
            size = max(1, min(200, int(body.get("pageSize", 50))))
            start = (page - 1) * size
            chunk = self.rooms[start:start + size]
            return 49, seq, {"code": 0, "rooms": chunk}
        if opcode == 64:  # room_join
            room_id = body.get("roomId", "")
            if hash(room_id) % 7 == 0:
                return 65, seq, {"code": 1001, "msg": "room is full"}
            return 65, seq, {"code": 0, "roomId": room_id, "ok": True}
        if opcode == 66:  # room_leave
            return 67, seq, {"code": 0}
        if opcode == 112:  # ping
            return 113, seq, {"code": 0}
        return None

    async def serve(self) -> None:
        server = await asyncio.start_server(self.handle, self.host, self.port)
        print(f"[mock] listening on {self.host}:{self.port} with {len(self.rooms)} rooms", flush=True)
        async with server:
            await server.serve_forever()


def main() -> int:
    parser = argparse.ArgumentParser(description="Mock YoHo server for local tests")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--drop-every", type=int, default=0, help="close the connection every N frames")
    parser.add_argument("--rooms", type=int, default=120)
    args = parser.parse_args()

    server = MockServer(args.host, args.port, drop_every=args.drop_every, room_count=args.rooms)
    try:
        asyncio.run(server.serve())
    except KeyboardInterrupt:
        print("[mock] stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
