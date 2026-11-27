# Changelog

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
