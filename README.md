# YoHo protocol bot

A bot that runs on a Linux server, connects to a room in the YoHo app over the app's own TCP/TLS
protocol with no emulator and no phone in the loop, scans the room list, filters it, joins a room,
stays for a set time, leaves, and starts again. It reconnects by itself with exponential backoff and
jitter, keeps a heartbeat, and writes one clear log line per event. In the same session it also opens
the account's boxes and records the rewards, and it signs in either with a token or with the account
and password, so no token has to be captured first.

Every opcode, wire field name and result code lives in `protocol_map.json`. The real protocol values
go in there, and no Python changes.

Beside the bot is the toolkit that produces those values from real traffic: a recording relay, a pcap
converter, a Frida hook over the app's socket calls and its cipher, an analyzer that infers opcodes
and writes a candidate map, and a server that speaks the same framing so the whole flow runs before
any credential exists.

This repository is a client delivery with the client's values removed. The protocol values that ship
are placeholders.

## What is in here

```
yoho-bot/
├── config.example.json     settings to copy to config.json
├── .env.example            the same settings as environment variables
├── protocol_map.json       opcodes, field names, result codes - the only file that changes
├── README.md               this file
├── README.ar.md            the same guide in Arabic, as delivered
├── CAPTURE.md              the capture guide, in Arabic
├── tools/
│   ├── capture_proxy.py    recording relay: every frame as a line, raw bytes when framing differs
│   ├── capture_pcap.py     classic pcap to the same recording (Ethernet, raw IP, Linux SLL/SLL2, loopback)
│   ├── frida_capture.js    socket calls and Cipher.doFinal, for pinned or encrypted sessions
│   ├── capture_analyze.py  report + candidate protocol_map with the evidence beside it
│   ├── capture_common.py   shared by the tools
│   └── mock_server.py      a server that speaks the same framing, 120 rooms, drops on command
└── yoho/
    ├── main.py             CLI
    ├── bot.py              supervisor: connect, handshake, login, loops, reconnect
    ├── adapter.py          ProtocolMap + DirectAdapter (opcodes, pending requests, events)
    ├── transport.py        FrameConnection: TCP/TLS and frame reads
    ├── frames.py           the frame: 14-byte header + JSON payload + codec
    ├── rooms.py            Room, RoomFilter, RoomScanner, RoomRunner
    ├── boxes.py            Box, BoxFilter, BoxScanner, BoxRunner, reward parsing
    ├── state.py            cooldowns, join history and box history (state.json)
    ├── config.py           config model, JSON loader, environment overrides
    ├── logging_setup.py    text or JSON lines, rotating file
    └── errors.py
```

## Requirements

- Python 3.10 or newer. No third-party packages.
- A direct network path to the endpoint (host and port).

```bash
cp config.example.json config.json     # or: cp .env.example .env
```

## Run it against the bundled server first

The bundled server speaks the same framing, so the whole flow can be watched before any real value
exists. One terminal for the server, one for the bot:

```bash
python3 tools/mock_server.py --port 9000 --drop-every 30
python3 -m yoho.main -c config.json
```

The log then reads `connecting`, `handshake ok`, `login ok`, `rooms scanned`, `joined room`,
`staying in room`, `left room`, and when the server drops the connection,
`session failed, reconnecting` followed by `connecting` again after the backoff.

A single scan, without staying running:

```bash
python3 -m yoho.main -c config.json --once
```

The boxes on their own, without the room loop:

```bash
python3 -m yoho.main -c config.json --open-boxes
```

The bundled server answers a password login and has three boxes, one of them empty, so both of those
run before any real value exists.

An interactive panel, if a menu is easier than flags:

```bash
python3 -m yoho.main --ui -c config.json
```

The panel shows the version, the app version, the server, whether the bot is running and for how long,
the last event, the dwell and scan timings, the login mode and the box loop, with a menu to start and
stop the bot, scan once, open the boxes once, edit the quick settings and read the last 20 log lines.

## Signing in

Two ways, chosen by `auth.mode`:

| mode | what it sends | when it is the right one |
|---|---|---|
| `password` | `account` + `password` | the normal case: the client's own account, no capture needed for a token |
| `token` | a token you already have | a token was captured, or handed over |
| `auto` | the token if one is set, otherwise the credentials | you want the token used when it exists |

A token the server returns after a password login is kept for the session, and written back to
`config.json` when `auth.cache_token` is true, so a reconnect can use it. A rejected token falls back
to the account and password once, which is what makes `auto` safe. `device_id` is generated when it is
left empty, and the same value is reused for the life of the process.

From the command line, without editing a file:

```bash
python3 -m yoho.main -c config.json --auth-mode password --account ACCOUNT --password PASSWORD
```

A password typed on the command line ends up in the shell history and in `ps`. On a server, put it in
`.env` or the environment instead; the settings section below has the variable names.

## The protocol map

The map is the integration. Keys:

| key | meaning |
|---|---|
| `framing.magic` / `framing.version` | the first two header bytes and the version byte, as hex |
| `opcodes.*` | the opcode of each operation (`hello`, `login`, `room_list`, `room_join`, `ping`, ...) |
| `fields.*` | the name each field carries on the wire (`deviceId`, `token`, `roomId`, ...) |
| `codes.*` | the result values (`ok`, `unauthorized`, `room_full`, ...) |

Missing keys fall back to the defaults in `yoho/adapter.py`, so a partial map still runs.

## Boxes and rewards

With `boxes.enabled` on, the session carries a second loop beside the room loop: list the account's
boxes, filter them, open them, read the rewards out of the reply, record the totals in `state.json`,
and wait `boxes.interval_seconds` before the next pass. It is a loop of its own so a box that is
refused cannot stop the room loop, and a box that failed cannot stop the next box.

The two calls are data-driven like everything else: `opcodes.box_list` and `opcodes.box_open`, with
`fields.box_id`, `fields.boxes`, `fields.rewards` and the rest in `protocol_map.json`. The reward
parser accepts the common shapes (a list under `rewards`, `items`, `drops`, `awards`, `prize`, or one
object, or the same again nested under `data`), so an unexpected key does not mean an empty result.

| key | what it does |
|---|---|
| `boxes.enabled` | run the box loop with the session |
| `boxes.interval_seconds` | how often it looks |
| `boxes.pages` / `page_size` | how much of the box list it pulls |
| `boxes.max_per_cycle` | how many boxes one pass may open |
| `boxes.open_count` | how many of the same box to open in one request |
| `boxes.only_types` / `skip_types` | keep, or refuse, by name or type |
| `boxes.min_count` | skip a box below this count |
| `boxes.open_attempts` / `retry_delay_seconds` | retries when a request times out |
| `boxes.cooldown_seconds` | leave a refused or failing box alone for this long |

A refused box (`box_empty`, `box_locked`, `insufficient`) goes on cooldown at once and is not retried;
a timeout is retried up to `open_attempts`. Both are logged with the code the server sent.

## Getting the real values: the capture toolkit

`CAPTURE.md` is the step-by-step guide (in Arabic, as delivered). In short, a session of login, room
list, entering a room for about 30 seconds and leaving can be recorded three ways, and all three feed
the same analyzer.

```bash
# 1. record through the relay
python3 tools/capture_proxy.py --listen 127.0.0.1:8888 \
    --target HOST:PORT --out capture.jsonl

# 2. analyze
python3 tools/capture_analyze.py capture.jsonl \
    --timeline 80 --report capture_report.md \
    --write-map protocol_map.capture.json

# 3. review, then apply
cp protocol_map.capture.json protocol_map.json
```

The report lists every opcode with its direction, count, length range and fields; maps each wire field
to a logical name; lists every integer that behaves like a result code with the values it took; and
infers the role of each opcode with a confidence and a reason. It writes a candidate map with the
evidence kept under a `capture` key. Nothing is applied automatically: the guesses are guesses, and
the report gives the reason for each one so it can be checked.

The other two routes:

```bash
# from a pcap recorded on the device (tcpdump, PCAPdroid)
python3 tools/capture_pcap.py yoho.pcap -o capture.jsonl

# from a session a proxy cannot see into (certificate pinning, or encryption in the app)
frida -U -f PACKAGE -l tools/frida_capture.js
python3 tools/capture_analyze.py yoho_capture.jsonl --source frida
```

## Settings worth knowing

| key | default | what it does |
|---|---|---|
| `scan.interval_seconds` | 60 | how often the room list is scanned |
| `scan.pages` / `scan.page_size` | 3 / 50 | how much of the list is pulled |
| `scan.min_users` / `max_users` | 5 / 5000 | people-count filter |
| `scan.keywords` / `exclude_keywords` | [] | words required in, or refused from, the name and tags |
| `scan.skip_locked` | true | skip locked rooms |
| `scan.max_candidates` | 10 | how many rooms one cycle may try |
| `join.join_attempts` | 3 | attempts per room |
| `join.dwell_seconds` | 120 | how long the bot stays |
| `join.rotate_rooms` / `room_cooldown_seconds` | true / 600 | leave a room alone after leaving it |
| `heartbeat.interval_seconds` / `max_missed` | 20 / 3 | ping cadence, and how many missed replies end the session |
| `reconnect.base_delay` / `max_delay` / `factor` / `jitter` | 1 / 60 / 2 / 0.3 | the backoff |
| `reconnect.max_attempts` | 0 | 0 means retry forever |
| `auth.mode` | token | `password`, `token` or `auto` |
| `auth.account` / `auth.password` | empty | used by `password` and `auto` |
| `auth.cache_token` | true | keep the token a password login returns |
| `boxes.enabled` | true | open the account's boxes alongside the rooms |
| `boxes.interval_seconds` / `max_per_cycle` / `open_count` | 300 / 10 / 1 | the box loop's pace and volume |
| `log.json` | false | true writes JSON lines instead of text |

## Settings from the environment

Everything above can come from the environment instead of the file, which is how a server runs it: the
password sits in the service's environment or in a `.env` file, never in a file inside the repository.

```bash
cp .env.example .env      # then fill in the client's values
python3 -m yoho.main      # no -c needed when the environment names the endpoint
```

The order is: the defaults in `yoho/config.py`, then `config.json` if it exists, then `.env`, then the
real environment. A variable set in the shell wins over the same variable in `.env`, and an empty
value is ignored rather than wiping a setting. `YOHO_CONFIG` sets the config path, `YOHO_ENV_FILE`
points at a `.env` somewhere else, and `YOHO_HOST` is what makes the file optional. The full list is
in `.env.example`; the load-bearing ones are `YOHO_HOST`, `YOHO_PORT`, `YOHO_AUTH_MODE`,
`YOHO_ACCOUNT`, `YOHO_PASSWORD`, `YOHO_APP_VERSION`, `YOHO_BOXES_ENABLED`. A bad value stops the bot
at startup with the variable's name, rather than starting with half a setting.

## Running it on a server

```bash
nohup python3 -m yoho.main -c config.json > bot.out 2>&1 &
```

or as a unit:

```ini
[Unit]
Description=YoHo room bot
After=network-online.target

[Service]
WorkingDirectory=/opt/yoho-bot
ExecStart=/usr/bin/python3 -m yoho.main -c /opt/yoho-bot/config.json
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

`SIGINT` and `SIGTERM` close the socket and exit in order.

## What is not in this repository

- The real protocol values: they belong to the client. The map ships with placeholders.
- Any credential, phone number, device id, session file or room id from the delivery. Settings are
  read from `config.json` or the environment, both of which git ignores; `config.example.json` and
  `.env.example` carry placeholders only.
- A deployment. The bot runs on the client's server, with the client's values.

## Tests

The suite is standard-library `unittest`, so it runs with the same interpreter and nothing installed:

```bash
python3 -m unittest discover -s tests -t .
```

It covers the frame codec (round trip, bad magic, bad version, a truncated header, a partial payload,
an oversized frame, a payload that is not JSON), the protocol map and its defaults, the room parser,
filter, scanner and join loop, the backoff bounds, the cooldown state, the capture splitter, the pcap
reader, the recording relay end to end, the analyzer's opcode, field and code tables and its role
inference, the bundled server's replies, the log formats, the terminal panel, and a full bot session
that reconnects after the server drops the connection. On top of that: the box parser and its
tolerant field names, the reward shapes, the box filter and scanner, the box loop's cap, retries,
cooldown and its refusal to swallow a lost connection, the box totals in the state file, every login
mode over a real socket (including the fallback from a rejected token), the box calls over the same
socket, and the config layers - the `.env` reader, the precedence between file, `.env` and the
environment, the optional config file, and a bad value stopping with its variable name.

CI runs the same suite on Python 3.10 and 3.12 on every push and pull request, and measures line
coverage with `coverage` (the project itself still needs no dependencies).

## Notes

- No emulator and no ADB are needed: it is an ordinary socket.
- If the payload is compressed or encrypted after the framing, either adjust `encode_json` /
  `decode_json` in `frames.py`, or put a decoding layer between `FrameConnection` and `DirectAdapter`.
- The endpoint has to be reachable from the server; some networks block the port.
