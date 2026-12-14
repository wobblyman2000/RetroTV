#!/usr/bin/env python3
"""
RetroTV Web Server & API (Zero external Python dependencies)
Runs on http://localhost:4250
"""

import http.server
import json
import os
import signal
import socketserver
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from engine import ChannelStore, MpvPlayer, VIDEO_EXTS, scan_folder_videos

PORT = 4250
PROJECT_DIR = Path(__file__).resolve().parent
WEB_DIR = PROJECT_DIR / "web"

store = ChannelStore()
player = MpvPlayer(store, api_port=PORT)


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
            shortcuts = []
            candidates = [
                ("Media Drive", "/run/media/dave/Media"),
                ("Mounted Drives", "/run/media/dave"),
                ("Home", os.path.expanduser("~")),
                ("Videos", os.path.expanduser("~/Videos")),
            ]
            for label, p in candidates:
                if os.path.isdir(p):
                    shortcuts.append({"label": label, "path": p})
            self._send_json({"shortcuts": shortcuts})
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

        if path == "/api/channels":
            folders = data.get("folders", [])
            if not folders:
                self._send_json({"ok": False, "error": "Please add at least one media folder."}, 400)
                return
            ch = store.upsert_channel(data)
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

            # If currently tuned channel was removed by a replace restore, clear pointer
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
            # If currently watching this channel, re-tune immediately to Episode 1 at 00:00
            if player.is_running() and player.current_channel_id == ch_id:
                player.tune(ch_id)
            live = store.get_live_state(ch, upcoming_count=10)
            self._send_json({"ok": True, "channel": {**ch, **live}})
            return

        if path == "/api/browse":
            target = data.get("path") or "/run/media/dave/Media"
            if not os.path.isdir(target):
                target = "/run/media/dave" if os.path.isdir("/run/media/dave") else os.path.expanduser("~")
            target = os.path.abspath(target)

            subdirs = []
            direct_videos = 0
            try:
                entries = sorted(os.listdir(target), key=str.lower)
            except PermissionError:
                self._send_json({"ok": False, "error": f"Permission denied: {target}"}, 403)
                return

            for entry in entries:
                if entry.startswith("."):
                    continue
                full = os.path.join(target, entry)
                if os.path.isdir(full):
                    subdirs.append({"name": entry, "path": full})
                elif os.path.isfile(full) and os.path.splitext(entry)[1].lower() in VIDEO_EXTS:
                    direct_videos += 1

            # Fast video count: direct files + 1 level of Season subfolders when <= 20 subdirs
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
            ch_id = data.get("channel_id")
            fullscreen = bool(data.get("fullscreen", True))
            if not ch_id:
                channels = store.list_channels()
                if channels:
                    ch_id = channels[0]["id"]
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
                ch = store.get_channel_by_number(int(ch_num))
                ch_id = ch["id"] if ch else None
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
    print(f"📺 RetroTV is running at http://localhost:{PORT}")
    print(f"📂 Channels config: {PROJECT_DIR / 'channels.json'}")
    try:
        server.serve_forever()
    finally:
        player.stop()


if __name__ == "__main__":
    main()
