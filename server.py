#!/usr/bin/env python3
"""
RetroTV Web Server & API (Zero external Python dependencies)
Runs on http://localhost:4250
Phone Remote available at http://<your-ip>:4250/remote
"""

import getpass
import http.server
import json
import os
import signal
import socket
import socketserver
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from engine import ChannelStore, MpvPlayer, SettingsStore, VIDEO_EXTS

PORT = 4250
PROJECT_DIR = Path(__file__).resolve().parent
WEB_DIR = PROJECT_DIR / "web"

settings = SettingsStore()
store = ChannelStore(settings=settings)
player = MpvPlayer(store, settings=settings, api_port=PORT)


def get_local_ip() -> str:
    """Best-effort LAN IP for Phone Remote convenience."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "localhost"


def build_shortcuts():
    """Build smart folder shortcuts from existing channels, last browsed path, and standard dirs."""
    seen = set()
    shortcuts = []

    def add(label: str, path: str):
        if not path:
            return
        norm = os.path.abspath(os.path.expanduser(path))
        if norm not in seen and os.path.isdir(norm):
            seen.add(norm)
            shortcuts.append({"label": label, "path": norm})

    # 1. Media roots inferred from configured channels (e.g. ~/Jellyfin Server Media)
    parent_counts = {}
    for ch in store.list_channels():
        for folder in ch.get("folders", []):
            p = Path(folder)
            for ancestor in (p.parent, p.parent.parent):
                a_str = str(ancestor)
                if a_str and a_str != "/" and a_str != os.path.expanduser("~") and os.path.isdir(a_str):
                    parent_counts[a_str] = parent_counts.get(a_str, 0) + 1
    for root_path, _ in sorted(parent_counts.items(), key=lambda kv: (-kv[1], len(kv[0])))[:3]:
        add(Path(root_path).name, root_path)

    # 2. Last browsed folder
    last_browse = settings.get("last_browse_path")
    if last_browse and os.path.isdir(last_browse):
        add("Last Folder", last_browse)

    # 3. Standard mounted drives & user directories
    user = getpass.getuser()
    add("Media Drive", f"/run/media/{user}/Media")
    add("Mounted Drives", f"/run/media/{user}")
    add("Videos", os.path.expanduser("~/Videos"))
    add("Home", os.path.expanduser("~"))

    return shortcuts


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class RetroTVHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(WEB_DIR), **kwargs)

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        super().end_headers()

    def log_message(self, format, *args):
        # Keep console output clean
        pass

    def _send_json(self, data, status=200):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/remote", "/remote/"):
            self.path = "/remote.html"
            super().do_GET()
            return

        if path == "/api/channels":
            channels = store.list_channels()
            enriched = []
            for ch in channels:
                live = store.get_live_state(ch, upcoming_count=10)
                enriched.append({
                    **ch,
                    "has_media": live["has_media"],
                    "video_count": live["video_count"],
                    "total_duration": live["total_duration"],
                    "now_playing": live["now_playing"],
                    "upcoming": live["upcoming"],
                    "error": live.get("error"),
                })
            self._send_json({"channels": enriched})
            return

        if path == "/api/guide":
            qs = parse_qs(parsed.query)
            try:
                hours = float(qs.get("hours", ["3"])[0])
                hours = max(1.0, min(12.0, hours))
            except (TypeError, ValueError):
                hours = 3.0
            self._send_json(store.get_guide_grid(hours=hours))
            return

        if path == "/api/settings":
            all_settings = settings.get_all()
            ip = get_local_ip()
            all_settings["remote_url"] = f"http://{ip}:{PORT}/remote"
            self._send_json(all_settings)
            return

        if path == "/api/channels/backup":
            payload = store.export_channels()
            date_str = datetime.now().strftime("%Y-%m-%d")
            filename = f"retrotv-channels-{date_str}.json"
            body = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        if path.startswith("/api/channels/") and path.endswith("/guide"):
            ch_id = path.split("/")[3]
            ch = store.get_channel(ch_id)
            if not ch:
                self._send_json({"error": "Channel not found"}, 404)
                return
            live = store.get_live_state(ch, upcoming_count=20)
            self._send_json({"channel": ch, **live})
            return

        if path == "/api/player/status":
            self._send_json(player.status())
            return

        if path == "/api/shortcuts":
            self._send_json({"shortcuts": build_shortcuts()})
            return

        super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            data = self._read_json()
        except Exception as e:
            self._send_json({"ok": False, "error": f"Invalid JSON: {e}"}, 400)
            return

        if path == "/api/settings":
            patch = {}
            invalidate = False

            if "normalize_audio" in data:
                player.set_normalize_audio(bool(data["normalize_audio"]))

            if "commercials_folder" in data:
                cf = str(data.get("commercials_folder") or "").strip()
                if cf and not os.path.isdir(cf):
                    self._send_json({"ok": False, "error": f"Commercials folder not found: {cf}"}, 400)
                    return
                patch["commercials_folder"] = cf
                invalidate = True

            if "commercials_per_break" in data:
                try:
                    cnt = max(0, min(5, int(data.get("commercials_per_break", 0))))
                except (TypeError, ValueError):
                    cnt = 0
                patch["commercials_per_break"] = cnt
                invalidate = True

            if patch:
                settings.update(patch)
            if invalidate:
                store.invalidate_cache()

            all_settings = settings.get_all()
            all_settings["remote_url"] = f"http://{get_local_ip()}:{PORT}/remote"
            self._send_json({"ok": True, "settings": all_settings})
            return

        if path == "/api/channels":
            folders = data.get("folders", [])
            if not folders:
                self._send_json({"ok": False, "error": "Please add at least one media folder."}, 400)
                return
            try:
                ch = store.upsert_channel(data)
            except ValueError as e:
                self._send_json({"ok": False, "error": str(e)}, 400)
                return
            live = store.get_live_state(ch, upcoming_count=10)
            if not live["has_media"]:
                self._send_json({
                    "ok": True,
                    "warning": "Channel saved, but 0 video files were found in the selected folder(s).",
                    "channel": {**ch, **live},
                })
                return
            self._send_json({"ok": True, "channel": {**ch, **live}})
            return

        if path == "/api/quick-setup/scan":
            parent_path = data.get("path", "")
            res = store.scan_quick_setup_folder(parent_path)
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/channels/quick-setup":
            shows = data.get("shows", [])
            mode = data.get("mode", "sequential")
            aspect = data.get("aspect", "auto")
            start_number = data.get("start_number")
            res = store.bulk_create_channels(
                shows,
                mode=mode,
                aspect=aspect,
                start_number=start_number,
            )
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/channels/clean-missing":
            dry_run = bool(data.get("dry_run", False))
            res = store.clean_missing_channels(dry_run=dry_run)
            if not dry_run and player.current_channel_id and not store.get_channel(player.current_channel_id):
                player.current_channel_id = None
            self._send_json(res)
            return

        if path == "/api/channels/clear":
            res = store.clear_all_channels()
            if player.is_running():
                player.stop()
            else:
                player.current_channel_id = None
            self._send_json(res)
            return

        if path == "/api/channels/restore":
            if isinstance(data, dict) and "backup" in data:
                backup_payload = data.get("backup")
                mode = str(data.get("mode", "replace")).strip().lower()
            else:
                backup_payload = data
                mode = "replace"

            res = store.import_channels(backup_payload, mode=mode)
            if not res.get("ok"):
                self._send_json(res, 400)
                return

            if player.current_channel_id and not store.get_channel(player.current_channel_id):
                player.current_channel_id = None

            self._send_json(res)
            return

        if path.startswith("/api/channels/") and path.endswith("/restart"):
            ch_id = path.split("/")[3]
            ch = store.restart_channel(ch_id)
            if not ch:
                self._send_json({"ok": False, "error": "Channel not found"}, 404)
                return
            if player.is_running() and player.current_channel_id == ch_id:
                player.tune(ch_id)
            live = store.get_live_state(ch, upcoming_count=10)
            self._send_json({"ok": True, "channel": {**ch, **live}})
            return

        if path == "/api/browse":
            target = data.get("path") or settings.get("last_browse_path")
            if not target or not os.path.isdir(target):
                shortcuts = build_shortcuts()
                target = shortcuts[0]["path"] if shortcuts else os.path.expanduser("~")
            target = os.path.abspath(target)

            subdirs = []
            direct_videos = 0
            try:
                entries = sorted(os.listdir(target), key=str.lower)
            except PermissionError:
                self._send_json({"ok": False, "error": f"Permission denied: {target}"}, 403)
                return

            settings.update({"last_browse_path": target})

            for entry in entries:
                if entry.startswith("."):
                    continue
                full = os.path.join(target, entry)
                if os.path.isdir(full):
                    subdirs.append({"name": entry, "path": full})
                elif os.path.isfile(full) and os.path.splitext(entry)[1].lower() in VIDEO_EXTS:
                    direct_videos += 1

            total_videos = direct_videos
            if len(subdirs) <= 20:
                for sd in subdirs:
                    try:
                        for sub_entry in os.listdir(sd["path"]):
                            if not sub_entry.startswith(".") and os.path.splitext(sub_entry)[1].lower() in VIDEO_EXTS:
                                total_videos += 1
                    except OSError:
                        pass

            parent = os.path.dirname(target) if target != "/" else "/"
            self._send_json({
                "ok": True,
                "current_path": target,
                "parent_path": parent,
                "subdirs": subdirs,
                "direct_videos": direct_videos,
                "total_videos": total_videos,
            })
            return

        if path == "/api/player/start":
            ch_id = data.get("channel_id") or player.get_startup_channel_id()
            fullscreen = bool(data.get("fullscreen", True))
            ok = player.start(fullscreen=fullscreen)
            if not ok:
                self._send_json({"ok": False, "error": "Failed to launch mpv"}, 500)
                return
            if ch_id:
                res = player.tune(ch_id)
                self._send_json(res)
                return
            self._send_json({"ok": True})
            return

        if path == "/api/player/stop":
            player.stop()
            self._send_json({"ok": True})
            return

        if path == "/api/player/tune":
            ch_id = data.get("channel_id")
            ch_num = data.get("number")
            if not ch_id and ch_num is not None:
                try:
                    num_int = int(ch_num)
                except (TypeError, ValueError):
                    self._send_json({"ok": False, "error": "Invalid channel number"}, 400)
                    return
                ch = store.get_channel_by_number(num_int)
                if not ch:
                    if player.is_running():
                        player._send_ipc(["show-text", f"CH {str(num_int).zfill(2)} — Not Found", 2500])
                    self._send_json({"ok": False, "error": f"Channel {num_int} not found"}, 404)
                    return
                ch_id = ch["id"]
            if not ch_id:
                self._send_json({"ok": False, "error": "Channel not specified"}, 400)
                return
            res = player.tune(ch_id)
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/player/next":
            res = player.step_channel(+1)
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/player/prev":
            res = player.step_channel(-1)
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/player/recall":
            res = player.recall_channel()
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/player/guide-osd":
            res = player.show_guide_osd()
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/player/subtitles":
            res = player.cycle_subtitles()
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/player/audio":
            res = player.cycle_audio()
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        if path == "/api/player/sleep":
            minutes = int(data.get("minutes", 0) or 0)
            after_episode = bool(data.get("after_episode", False))
            res = player.set_sleep_timer(minutes=minutes, after_episode=after_episode)
            self._send_json(res)
            return

        if path == "/api/player/sleep/cycle":
            res = player.cycle_sleep_timer()
            self._send_json(res)
            return

        if path == "/api/player/volume":
            action = data.get("action", "up")
            self._send_json(player.set_volume(action))
            return

        if path == "/api/player/fullscreen":
            self._send_json(player.toggle_fullscreen())
            return

        if path == "/api/player/osd":
            player.show_osd()
            self._send_json({"ok": True})
            return

        self._send_json({"ok": False, "error": "Unknown endpoint"}, 404)

    def do_DELETE(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith("/api/channels/"):
            ch_id = path.split("/")[3]
            deleted = store.delete_channel(ch_id)
            if deleted:
                if player.current_channel_id == ch_id:
                    player.current_channel_id = None
                self._send_json({"ok": True})
            else:
                self._send_json({"ok": False, "error": "Channel not found"}, 404)
            return
        self._send_json({"ok": False, "error": "Unknown endpoint"}, 404)


def main():
    def handle_sig(signum, frame):
        print("\n🛑 Stopping RetroTV...")
        player.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    server = ThreadingHTTPServer(("0.0.0.0", PORT), RetroTVHandler)
    ip = get_local_ip()
    print(f"📺 RetroTV is running at http://localhost:{PORT}")
    print(f"📱 Phone Remote: http://{ip}:{PORT}/remote")
    print(f"📂 Channels config: {PROJECT_DIR / 'channels.json'}")
    try:
        server.serve_forever()
    finally:
        player.stop()


if __name__ == "__main__":
    main()
