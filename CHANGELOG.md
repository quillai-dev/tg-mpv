# Changelog

## 0.3.3

- Fix: subscription / VIP / payment / ad / "close" buttons sent by a bot are no longer offered as results (and never clicked). Result titles such as "Star Wars" or "Upgrade" are not affected.
- When a bot answers with link cards ("click here to watch") instead of video files, tg-mpv now says so and lists the links, instead of showing the bot's ads as results.
- `--debug` prints the links found in the bot's messages.

## 0.3.2

- Fix: no more long `ClientConnectionResetError` traceback when mpv seeks or quits (the player hanging up is normal). Real streaming failures are now reported once, in one line.

## 0.3.1

- Fix (resume): a stream cut by the network (mpv reports end-of-file mid-video) is no longer treated as "finished", so "Resume from ..." keeps working; a message explains what happened.
- Resume position is now pushed by mpv (`observe_property`) instead of polled every 2s.
- A failed write of history/catalog/preferences now prints a warning (once) instead of failing silently; state files are written compactly.

## 0.3.0


- **`tg-mpv --setup`**: guided first-time setup. Explains how to get your own Telegram `api_id`/`api_hash`
  (opens the page), asks for the default bot, installs mpv if it is missing, puts mpv on PATH, and logs you in.
- Credentials are saved privately (`credentials.json`, owner-only) so no environment variables are needed;
  environment variables still take precedence.
- mpv installed but not on PATH (typical on Windows) is now found automatically; on Windows its folder is added
  to the user PATH (registry, not `setx`) and its full path is recorded in `config.toml` (`[mpv] bin`).
- **Download to disk**: `--download` (and a "Download to disk instead" choice in the start menu). Resumable `.part` files, never overwrites, checks free space, shows progress/speed/ETA, saves subtitles next to the video. Folder: `--output-dir`, `TG_MPV_DOWNLOAD_DIR` or `[download] dir` (default `~/Downloads/tg-mpv`).
- Running `tg-mpv` with no query in a terminal now asks what you want to watch.
- Commands that need credentials offer to run the setup instead of failing.

## 0.2.0

- Video list: **load more** (`n`), **filter** (`f 1080p`, `f S04`) and **sort by size** (`s`).
- **Next episode** offer after an episode ends; works from a local catalog without searching.
- **Resume** where you stopped; `--start HH:MM:SS|begin`; remembered **skip-intro** point per series.
- `--continue`, `--history`, `--doctor`, `--config`, `--install-mpv`.
- **Quality preference** (`--quality`, `--max-size`, `--auto`, or `[preferences]` in `config.toml`).
- **Reworded searches** when nothing is found; learns how the bot behaves (delay, "load more" labels).
- **Subtitles** sent by the bot are loaded into mpv.
- Single-instance lock with a clear message instead of `database is locked`.
- Automatic retries for network errors; clean shutdown on Ctrl+C / terminal close.
- **Linux, macOS and Windows** support (config paths, locking, mpv IPC, console encoding).
- Fix: waits long enough for slow bots to send their results (previously "No playable video was found").

## 0.1.0

- First release: search a Telegram bot, stream the chosen video into mpv over a localhost-only HTTP range server.
