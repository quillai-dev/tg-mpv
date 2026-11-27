# tg-mpv

**Author:** Mohammed Eisa ([quillai](https://github.com/quillai-dev)) · **Repo:** <https://github.com/quillai-dev/tg-mpv> · **License:** GPL-3.0-or-later

Search for video content through a Telegram bot (by default `@weeceebot`) and
play the result directly in `mpv` — **without ever downloading the whole
file to disk first.**

```
tg-mpv "movie name"
```

tg-mpv connects to Telegram as *your own account* (via MTProto/Telethon),
talks to the bot, lets you pick a search result and a quality/version, then
starts a tiny localhost-only HTTP server that translates HTTP `Range`
requests into Telegram partial-media downloads on the fly. `mpv` plays the
localhost URL and can seek freely; only the bytes actually needed are ever
pulled from Telegram.

---

## Architecture

```
                    Telegram
                       │
                       │ MTProto (Telethon, your account)
                       ▼
                ┌──────────────┐
                │    tg-mpv    │
                │              │
                │  Telegram    │  telegram.py — session, login, connection
                │    client    │
                │      │       │
                │      ▼       │
                │ Bot adapter  │  bot.py — talks to @weeceebot generically
                │      │       │
                │      ▼       │
                │ Media object │  media.py — detect/describe playable video
                │      │       │
                │      ▼       │
                │ HTTP Range   │  server.py — localhost HTTP, Range parsing
                │   server     │  stream.py — Range → Telethon iter_download
                └──────┬───────┘
                       │
              127.0.0.1 HTTP (Range)
                       │
                       ▼
                      mpv          player.py — subprocess lifecycle
```

Data flow for a seek:

```
mpv  --Range: bytes=50000000---> local HTTP server --offset=50000000--> Telegram
mpv  <---------------- bytes, streamed as they arrive ----------------- Telegram
```

No component downloads the complete file. `stream.py` uses Telethon's
`iter_download(..., offset=..., limit=...)` to fetch only the requested,
chunk-aligned byte span, and forwards each chunk to the HTTP response as
soon as it arrives (`aiohttp.web.StreamResponse.write()`), respecting the
client's backpressure — nothing is buffered in memory beyond a handful of
~512 KiB chunks.

### Module responsibilities

| Module | Responsibility |
|---|---|
| `cli.py` | Argument parsing, orchestration, error → exit-code mapping |
| `config.py` | Environment variables, optional TOML file, XDG paths |
| `telegram.py` | Telethon client, login/session lifecycle |
| `bot.py` | Multi-bot adapter registry, generic LOAD_MORE pagination, query → buttons → media |
| `media.py` | MIME/attribute-based video detection & metadata |
| `server.py` | Localhost aiohttp server, `Range` header parsing, HTTP semantics |
| `stream.py` | `Range` → Telegram `iter_download` translation, small chunk cache |
| `player.py` | `mpv` subprocess launch/terminate |

`bot.py` is intentionally isolated: if `@weeceebot`'s UI changes, only that
module should need updating. The streaming engine (`server.py`/`stream.py`)
works against any Telethon media object, independent of how it was found.

---

## Requirements

- Python 3.11+
- [`mpv`](https://mpv.io/) installed and on `PATH` (or point `MPV` at it)
- A Telegram account
- Telegram API credentials (`api_id` / `api_hash`) from
  <https://my.telegram.org/apps>

Python dependencies (installed automatically): `telethon>=1.44`, `aiohttp>=3.9`.

No Flask/Django/FastAPI, no database, no Docker, no background daemon.

---

## Installation

```bash
git clone https://github.com/quillai-dev/tg-mpv.git
cd tg-mpv
python3 -m pip install -e .
```

This installs the `tg-mpv` console script. Alternatively, run directly from
a checkout without installing:

```bash
./bin/tg-mpv --help
```

---

## Telegram API credentials

1. Go to <https://my.telegram.org/apps> and create an application to obtain
   an `api_id` and `api_hash`.
2. Export them (e.g. in your shell profile):

   ```bash
   export TG_MPV_API_ID=123456
   export TG_MPV_API_HASH='xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'
   ```

Credentials are **only** ever read from these environment variables. They
are never written to the config file, never logged, and never printed.

---

## First login

```bash
tg-mpv --login
```

You'll be asked for your phone number, the login code Telegram sends you,
and (if enabled) your two-factor password. None of these are stored — only
the resulting Telethon session is saved, to:

```
~/.config/tg-mpv/telegram.session
```

This session file **is a credential**: anyone with it can act as your
Telegram account. Treat it like an SSH private key (the directory is
created with `0700` permissions).

> **Note:** this is a separate session from Telegram Desktop. tg-mpv does
> not read, extract, or otherwise touch Telegram Desktop's local database —
> it authenticates independently via Telethon.

Check your session at any time:

```bash
tg-mpv --status
```

Remove it:

```bash
tg-mpv --logout
```

---

## Configuration

Everything works out of the box from environment variables — no config
file required.

| Variable | Default | Meaning |
|---|---|---|
| `TG_MPV_API_ID` | *(required)* | Telegram API ID |
| `TG_MPV_API_HASH` | *(required)* | Telegram API hash |
| `TG_MPV_BOT` | `@weeceebot` | Bot username to query |
| `TG_MPV_HOST` | `127.0.0.1` | Local server bind address (forced to `127.0.0.1` if changed) |
| `TG_MPV_PORT` | `0` | Local server port (`0` = OS picks a free port) |
| `TG_MPV_CHUNK_SIZE` | `524288` | Telegram request chunk size in bytes (512 KiB) |
| `TG_MPV_CACHE_SECS` | `45` | `mpv --cache-secs` value |
| `MPV` | `mpv` | Path to the mpv binary |

An optional TOML file at `~/.config/tg-mpv/config.toml` may override the
non-secret defaults above (never credentials):

```toml
[telegram]
bot = "@weeceebot"

[server]
host = "127.0.0.1"
port = 0

[stream]
chunk_size = 524288

[mpv]
cache_secs = 45
```

Environment variables always take precedence over the file.

---

## Usage

```bash
tg-mpv "movie name"
```

Typical session:

```
$ tg-mpv "Some Movie 2023"
Searching @weeceebot for: Some Movie 2023

Results:
  [1] Some Movie (2023) 1080p
  [2] Some Movie (2023) 720p
Select: 1

Available videos:
  [1] Some.Movie.2023.1080p.mkv  3.2 GB  (1920x1080, 2:04:11)
Select: 1

Selected: Some.Movie.2023.1080p.mkv (3.2 GB)
Streaming endpoint: http://127.0.0.1:53412/stream (localhost only)
Launching mpv...
```

`mpv` opens and plays immediately; seeking forward/backward works like a
normal local file, but nothing beyond what you've watched/sought to is ever
fetched or stored.

### Choosing a bot

By default tg-mpv talks to `@weeceebot`. Pass `--bot` to use a different
bot instead (also settable via `TG_MPV_BOT`):

```bash
tg-mpv --bot @weeceebot "Mr Robot"
tg-mpv --bot @anotherbot "Mr Robot"
```

Bots without a dedicated adapter automatically fall back to a generic,
pattern-based adapter -- no code changes needed to try a new bot.

### Pagination ("Load More")

When a bot returns more results than fit in one message (e.g. "10 of 46"),
tg-mpv detects the pagination control generically -- by button text
patterns (in several languages), callback data hints, and visible
result-count text -- not by hardcoding one bot's exact button string.
Loading more accumulates onto the existing list rather than replacing it:

```
Results:
  [1] S04E01
  [2] S04E02
  ...
  [10] S04E10
  [n] Load more
  [q] Quit
Select: n

Results:
  [1] S04E01
  ...
  [20] S04E20
  [n] Load more
  [q] Quit
Select: 17
```

`[n] Load more` disappears automatically once the bot stops offering a
pagination button (e.g. `46/46`), and duplicate results are never added
when paginating. There is no `[b] Back` option, since the underlying bot
workflow doesn't offer one.

### Debug mode

```bash
tg-mpv --debug "movie name"
```

Prints structured information about every message the bot sends, e.g.:

```
MESSAGE
-------
id: 4821
sender: 5432100123
date: 2026-08-18 10:03:11+00:00
text: 'Found 2 results:'

MEDIA
-----
type: video
mime: video/x-matroska
filename: Some.Movie.2023.1080p.mkv
size: 3.2 GB
duration: 7451.0
resolution: 1920x1080

BUTTONS
-------
[0] Some Movie (2023) 1080p
[1] Some Movie (2023) 720p
```

Debug mode never prints API hashes, login codes, 2FA passwords, or session
contents.

---

## Streaming architecture (details)

- The local HTTP server exposes exactly one path, `/stream`, for exactly
  the single media object selected in that run. It is not a general file
  proxy.
- `Range: bytes=X-Y` requests are parsed per RFC 7233 (open-ended, suffix,
  and bounded forms) and validated; out-of-bounds ranges get `416 Range Not
  Satisfiable`, malformed headers get `400`.
- Byte ranges are aligned down to `TG_MPV_CHUNK_SIZE` boundaries and
  fetched via `TelegramClient.iter_download(offset=..., request_size=...,
  limit=...)`, then trimmed to the exact requested span before being
  written to the HTTP response — so arbitrary (non-chunk-aligned) ranges
  are served correctly.
- A small bounded LRU cache (default 8 chunks, ~4 MiB at default chunk
  size) avoids re-fetching from Telegram when a player re-requests the same
  header bytes (common when parsing container metadata such as an MP4
  `moov` atom) or issues overlapping probe requests.
- Chunks are streamed to the client as they arrive; nothing is buffered in
  full, so memory usage stays flat regardless of file size.

---

## mpv configuration

tg-mpv launches mpv via `asyncio.create_subprocess_exec` (never a shell)
with:

```
--cache=yes
--cache-secs=<TG_MPV_CACHE_SECS, default 45>
--force-seekable=yes
--demuxer-seekable-cache=yes
--keep-open=yes
```

Override the binary with `MPV=/path/to/mpv`. mpv's own network cache
handles smooth playback and read-ahead; tg-mpv does not attempt to
duplicate that on disk.

---

## Security

- The HTTP server binds **only** to `127.0.0.1` (or `localhost`); it is
  never exposed on `0.0.0.0` or any other interface, even if misconfigured
  (`server.py` refuses to start otherwise, and `config.py` forces the host
  back to `127.0.0.1` with a warning).
- The endpoint serves exactly the one media object selected for that run —
  it is not a generic file/proxy server and cannot be redirected to
  arbitrary paths.
- No `shell=True` / `os.system()` is used anywhere.
- `Range` headers are strictly validated; invalid or out-of-bounds values
  are rejected with proper HTTP status codes.
- The Telegram session file (`~/.config/tg-mpv/telegram.session`) is a
  credential. It, the API hash, login codes, and 2FA passwords are never
  logged or printed, in debug mode or otherwise.
- The local server is stopped in a `finally` block as soon as `mpv` exits
  or the process is interrupted (`Ctrl+C` / `SIGTERM`), so no orphaned
  server or process is left behind.

---

## Troubleshooting

**"Telegram credentials are missing."**
Export `TG_MPV_API_ID` and `TG_MPV_API_HASH` (see above).

**"Telegram session is not authorized."**
Run `tg-mpv --login`.

**"mpv was not found."**
Install mpv, or set `MPV=/path/to/mpv`.

**"No playable video was found in the bot response."**
Re-run with `tg-mpv --debug "query"` to see exactly what the bot sent back
and adjust your query, or inspect whether the bot's UI has changed (see
Limitations below).

---

## Limitations

- `@weeceebot`'s actual workflow (menus, button labels, number of steps)
  was not verified against a live bot session in the environment this was
  built in; `bot.py` implements a **generic** query → inline-buttons →
  media adapter that should handle common Telegram search-bot patterns
  (multi-message bursts, nested menus, in-place message edits), but may
  need small adjustments if `@weeceebot`'s current UI differs meaningfully.
  All bot-specific assumptions are isolated to `bot.py`; the rest of the
  pipeline is bot-agnostic.
- Only single-range `Range` requests are honored (the first range of a
  request), which matches how mpv/ffmpeg actually request media; true
  multi-range (`multipart/byteranges`) responses are not implemented, as
  they are not needed for this use case.
- Telegram enforces its own per-account rate limits on media downloads;
  very aggressive seeking may occasionally be throttled by Telegram itself.
- This tool accesses content exposed by a third-party bot; you are
  responsible for complying with Telegram's Terms of Service and applicable
  law in your jurisdiction.

---

## Development

```bash
python3 -m pip install -e '.[dev]'
python3 -m pytest
```

Tests cover `Range` header parsing (valid/invalid/out-of-bounds forms), the
HTTP server's status codes and headers (200/206/416/400, `HEAD`,
`Content-Length`, `Content-Range`, `Accept-Ranges`, `Content-Type`), media
detection (video message, video-as-document, non-video document, text-only
message), and configuration loading (env vars, defaults, missing
credentials). No real Telegram account or network access is required to
run the test suite; live bot interaction is inherently manual/integration
territory and is exercised via `tg-mpv --debug`.

Project layout:

```
tg-mpv/
├── bin/
│   └── tg-mpv            # runnable without installation
├── tg_mpv/
│   ├── __init__.py
│   ├── cli.py
│   ├── config.py
│   ├── telegram.py
│   ├── bot.py
│   ├── media.py
│   ├── server.py
│   ├── stream.py
│   └── player.py
├── tests/
├── pyproject.toml
└── README.md
```

## Author

**Mohammed Eisa** — [quillai](https://github.com/quillai-dev)

## Repository

<https://github.com/quillai-dev/tg-mpv>

## License

GPL-3.0-or-later — see [LICENSE](LICENSE) for the full text.

## Extra features

- **Load more**: in the video list type `n` to load the next page of results.
- **Filter / sort**: `f 1080p`, `f S04`, `f` (clear), `s` (sort by size); or `--filter TEXT` / `--sort size`.
- **Next episode**: after an episode ends tg-mpv offers the next one (`S04E12` -> `S04E13`).
- **Resume**: positions are saved in `~/.config/tg-mpv/history.json`; you are offered "Resume from HH:MM:SS".
- **Start position**: `--start 00:36:06` or `--start begin` (otherwise you are asked).
- **History**: `tg-mpv --history` lists recent videos and replays one.
- **Subtitles**: `.srt/.ass/.vtt` files sent by the bot are loaded into mpv (`--no-subs` to disable).
- **Single instance**: a second tg-mpv gets a clear message instead of `database is locked`.
- **Cleanup**: Ctrl+C / Ctrl+Z / closing the terminal stop mpv and release the session.
- **Retries**: transient network errors are retried automatically.

## Smarter features

- **`tg-mpv --doctor`**: checks Python, libraries, mpv, API credentials, session, the bot, the lock and your saved data, and tells you how to fix each problem.
- **`tg-mpv --continue`**: resumes the last unfinished video, or opens the next episode of the last finished one -- straight from the chat when it is in your catalog, without searching.
- **Reworded searches**: if nothing is found, tg-mpv retries without the year/punctuation/episode tag and remembers the wording that worked.
- **Quality preference**: `--quality 1080p`, `--max-size 2GB` (or `[preferences]` in `config.toml`). The best match is marked and chosen with Enter; `--auto` picks it automatically when the list is just one episode in several qualities.
- **Skip intro**: a start time you type for an episode is offered as "Skip intro" for the next episodes of that series.
- **Learns the bot**: how slow it usually is and which buttons mean "load more" (stored in `prefs.json`).
- **`tg-mpv --config`**: creates `~/.config/tg-mpv/config.toml` with commented defaults and shows the effective settings.

## Platforms: Linux, macOS, Windows

tg-mpv runs on all three. Install [mpv](https://mpv.io) and make sure it is on your `PATH` (or set `MPV` to its full path):

| | install mpv | set your Telegram API values (from https://my.telegram.org/apps) |
|---|---|---|
| Linux | `sudo apt install mpv` / `sudo dnf install mpv` / `sudo pacman -S mpv` | `export TG_MPV_API_ID=...` and `export TG_MPV_API_HASH='...'` |
| macOS | `brew install mpv` | same as Linux |
| Windows | `scoop install mpv` or `choco install mpvio` (or download from https://mpv.io/installation) | PowerShell: `setx TG_MPV_API_ID "..."` and `setx TG_MPV_API_HASH "..."`, then open a new terminal |

`pip install .` installs all the *Python* dependencies (telethon, aiohttp). mpv is a native program, so pip cannot install it -- instead run **`tg-mpv --install-mpv`**: it finds your package manager (Scoop/Chocolatey, Homebrew, apt/dnf/pacman/zypper), shows the exact command and runs it after you confirm. Starting a video without mpv installed offers the same thing automatically.

Then run `tg-mpv --doctor` to check everything. If the `tg-mpv` command is not found (common on Windows), use `python -m tg_mpv ...` instead.

Where settings, session and history live:

- Linux / macOS: `~/.config/tg-mpv` (or `$XDG_CONFIG_HOME/tg-mpv`)
- Windows: `%APPDATA%\tg-mpv`
- Any platform: set `TG_MPV_CONFIG_DIR` to choose another folder.

Notes: on Windows, resume-position tracking talks to mpv through a named pipe; if that ever fails, playback still works and only "resume where I stopped" is skipped. `Ctrl+Z` handling is Linux/macOS only; on Windows use `Ctrl+C`.
