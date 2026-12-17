# RetroTV

A dead-simple, zero-jargon personal TV engine powered directly by `mpv` and `ffprobe`.

## Why RetroTV?
- **No symlinks, no `catalog/` folders, no `standard` vs `loop` traps** — just point a channel directly at your media folder(s).
- **Schedules never expire** — live broadcast positions are calculated in real time from each channel's start clock, so it works today, next week, and next year without ever rebuilding a database.
- **Zero external Python dependencies** — uses Python 3 standard library + `mpv` + `ffprobe`.
- **Real TV polish** — remembers your last channel & volume, normalizes loudness across eras (`dynaudnorm`), pre-queues the next episode seamlessly, supports optional retro commercials/bumpers, a cable-style TV Guide grid, Sleep Timer, and a Wi-Fi Phone Remote.

## Usage
```bash
./start.sh   # Launches RetroTV and opens http://localhost:4250
./stop.sh    # Stops the server and TV player
```

- **Web Manager & TV Guide**: `http://localhost:4250`
- **Phone Remote (Wi-Fi)**: `http://<your-pc-ip>:4250/remote` (exact link shown in **⚙ Settings**)

## Keyboard & FLIRC Remote Shortcuts Inside the TV Window (`mpv`)
- **Next / Previous Channel**: `Page Up` / `Up Arrow` and `Page Down` / `Down Arrow` (automatically skips dead/unmounted channels)
- **Direct Channel Number Entry**: `0`–`9` (or Numpad `0`–`9`), press `Enter` or wait 1.3s to tune
- **Last Channel (Recall)**: `Backspace` / `b`
- **On-Screen TV Guide**: `g`
- **Channel Info & Up Next Banner**: `i`
- **Volume Up / Down**: `Right Arrow` / `Left Arrow` / `Volume Up` / `Volume Down` / `+` / `-`
- **Mute**: `m` / `Mute` / `F8`
- **Cycle Subtitles**: `s`
- **Cycle Audio Track**: `a`
- **Cycle Sleep Timer**: `t` (Off → 30m → 60m → 90m → End of Episode)
- **Toggle Fullscreen**: `Enter` (OK) / `Esc` / `f` / `F11` / `Tab` / `\`
- **Close TV Window**: `q`
