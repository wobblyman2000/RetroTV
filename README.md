# RetroTV

A dead-simple, zero-jargon personal TV engine powered directly by `mpv` and `ffprobe`.

## Why RetroTV?
- **No symlinks, no `catalog/` folders, no `standard` vs `loop` traps** — just point a channel directly at your media folder(s).
- **Schedules never expire** — live broadcast positions are calculated in real time from each channel's start clock, so it works today, next week, and next year without ever rebuilding a database.
- **Zero external Python dependencies** — uses Python 3 standard library + `mpv` + `ffprobe`.

## Usage
```bash
./start.sh   # Launches RetroTV and opens http://localhost:4250
./stop.sh    # Stops the server and TV player
```

## Keyboard Shortcuts Inside the TV Window (`mpv`)
- `Page Up` / `Up Arrow`: Next Channel
- `Page Down` / `Down Arrow`: Previous Channel
- `i`: Show Channel & Episode OSD Banner
- `f`: Toggle Fullscreen
- `m`: Mute
- `q`: Close TV Window
