#!/usr/bin/env python3
"""
RetroTV Core Engine
- Live broadcast clock math (schedules NEVER expire)
- Fast parallel ffprobe duration cache
- Direct mpv IPC controller (no SQLite, no symlinks, no catalog rebuilds)
"""

import concurrent.futures
import hashlib
import json
import os
import random
import re
import shutil
import socket
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

VIDEO_EXTS = {
    ".mp4", ".mkv", ".avi", ".mov", ".m4v", ".webm",
    ".ts", ".mpg", ".mpeg", ".flv", ".wmv", ".ogv"
}

PROJECT_DIR = Path(__file__).resolve().parent
CHANNELS_FILE = PROJECT_DIR / "channels.json"
CACHE_FILE = PROJECT_DIR / "duration_cache.json"
MPV_SOCKET = "/tmp/retrotv_mpv.sock"


def natural_sort_key(text: str) -> List[Any]:
    """Sort strings naturally so Season 2 comes before Season 10 and S01E02 before S01E10."""
    parts = re.split(r"(\d+)", text.lower())
    return [int(p) if p.isdigit() else p for p in parts]


def clean_episode_title(filepath: str) -> str:
    """Turn a filename into a clean human-readable episode title."""
    name = Path(filepath).stem
    name = re.sub(r"[._]+", " ", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name


def probe_duration(filepath: str) -> float:
    """Return video duration in seconds using ffprobe, or fallback 1800.0 if unreadable."""
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                filepath,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        val = float(res.stdout.strip())
        if val > 0.5:
            return val
    except Exception:
        pass
    return 0.0


class DurationCache:
    """Thread-safe persistent cache of video durations keyed by path + mtime + size."""

    def __init__(self, cache_path: Path = CACHE_FILE):
        self.cache_path = cache_path
        self._lock = threading.Lock()
        self._data: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self):
        if self.cache_path.exists():
            try:
                with open(self.cache_path, "r", encoding="utf-8") as f:
                    self._data = json.load(f)
            except Exception:
                self._data = {}

    def _save(self):
        tmp = self.cache_path.with_suffix(".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._data, f, indent=2)
            os.replace(tmp, self.cache_path)
        except Exception:
            pass

    def get_durations(self, filepaths: List[str]) -> Dict[str, float]:
        """Return {filepath: duration_sec} for all valid videos, probing uncached files in parallel."""
        results: Dict[str, float] = {}
        to_probe: List[Tuple[str, float, int]] = []

        with self._lock:
            for fp in filepaths:
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                entry = self._data.get(fp)
                if entry and entry.get("mtime") == st.st_mtime and entry.get("size") == st.st_size:
                    dur = float(entry.get("duration", 0.0))
                    if dur > 0:
                        results[fp] = dur
                else:
                    to_probe.append((fp, st.st_mtime, st.st_size))

        if to_probe:
            def _worker(item: Tuple[str, float, int]):
                fp, mtime, size = item
                return fp, mtime, size, probe_duration(fp)

            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                for fp, mtime, size, dur in pool.map(_worker, to_probe):
                    if dur > 0:
                        results[fp] = dur
                        with self._lock:
                            self._data[fp] = {"mtime": mtime, "size": size, "duration": dur}

            with self._lock:
                self._save()

        return results


def scan_folder_videos(folder: str) -> List[str]:
    """Recursively find all video files in a folder, naturally sorted."""
    found: List[str] = []
    if not folder or not os.path.isdir(folder):
        return found

    for root, dirs, files in os.walk(folder, followlinks=True):
        dirs[:] = sorted(
            [d for d in dirs if not d.startswith(".")],
            key=natural_sort_key,
        )
        for fname in sorted(files, key=natural_sort_key):
            if fname.startswith("."):
                continue
            ext = os.path.splitext(fname)[1].lower()
            if ext in VIDEO_EXTS:
                found.append(os.path.join(root, fname))

    found.sort(key=natural_sort_key)
    return found


class ChannelStore:
    """Manages channels.json and live broadcast schedule calculations."""

    def __init__(self, channels_path: Path = CHANNELS_FILE, cache: Optional[DurationCache] = None):
        self.channels_path = channels_path
        self.cache = cache or DurationCache()
        self._lock = threading.Lock()
        self._channels: List[Dict[str, Any]] = []
        self._playlist_memo: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
        self._load()

    def _load(self):
        if self.channels_path.exists():
            try:
                with open(self.channels_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                self._channels = raw.get("channels", [])
            except Exception:
                self._channels = []
        else:
            self._channels = []
            self._seed_default_channel()

    def _seed_default_channel(self):
        """If Astro Boy exists on Dave's drive, pre-create Channel 1 (WOBTV) ready to watch."""
        astro_dir = "/run/media/dave/Media/Cartoons/Astro Boy (1982)"
        if os.path.isdir(astro_dir):
            self._channels = [
                {
                    "id": "ch-1",
                    "number": 1,
                    "name": "WOBTV",
                    "folders": [astro_dir],
                    "mode": "sequential",
                    "epoch": time.time(),
                    "aspect": "4:3",
                }
            ]
            self._save()

    def _save(self):
        self._channels.sort(key=lambda c: int(c.get("number", 999)))
        tmp = self.channels_path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"channels": self._channels}, f, indent=2)
        os.replace(tmp, self.channels_path)

    def list_channels(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(c) for c in self._channels]

    def get_channel(self, channel_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for c in self._channels:
                if c["id"] == channel_id:
                    return dict(c)
        return None

    def get_channel_by_number(self, number: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            for c in self._channels:
                if int(c.get("number", -1)) == int(number):
                    return dict(c)
        return None

    def upsert_channel(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        ch_id = payload.get("id")
        number = int(payload.get("number", 1))
        name = str(payload.get("name", f"Channel {number}")).strip() or f"Channel {number}"
        folders = [str(p).strip() for p in payload.get("folders", []) if str(p).strip()]
        mode = payload.get("mode", "sequential")
        if mode not in ("sequential", "shuffle", "interleave"):
            mode = "sequential"
        aspect = payload.get("aspect", "auto")
        if aspect not in ("auto", "4:3", "16:9"):
            aspect = "auto"

        with self._lock:
            existing = next((c for c in self._channels if c["id"] == ch_id), None) if ch_id else None
            if existing:
                existing["number"] = number
                existing["name"] = name
                existing["folders"] = folders
                existing["mode"] = mode
                existing["aspect"] = aspect
                if payload.get("reset_epoch"):
                    existing["epoch"] = time.time()
                result = dict(existing)
            else:
                new_id = f"ch-{int(time.time() * 1000)}"
                new_ch = {
                    "id": new_id,
                    "number": number,
                    "name": name,
                    "folders": folders,
                    "mode": mode,
                    "epoch": time.time(),
                    "aspect": aspect,
                }
                self._channels.append(new_ch)
                result = dict(new_ch)

            self._playlist_memo.pop(result["id"], None)
            self._save()

        # Immediately probe durations so the user gets instant feedback
        playlist = self.build_playlist(result, force_refresh=True)
        result["video_count"] = len(playlist)
        result["total_duration"] = sum(item["duration"] for item in playlist)
        return result

    def scan_quick_setup_folder(self, parent_folder: str) -> Dict[str, Any]:
        """Scan immediate subdirectories of a parent folder for Quick Setup channel creation."""
        target = str(parent_folder or "").strip()
        if not target or not os.path.isdir(target):
            return {"ok": False, "error": f"Folder not found: {target}"}

        target = os.path.abspath(target)
        try:
            entries = sorted(os.listdir(target), key=natural_sort_key)
        except PermissionError:
            return {"ok": False, "error": f"Permission denied: {target}"}
        except OSError as e:
            return {"ok": False, "error": f"Could not read folder: {e}"}

        with self._lock:
            existing_single_folders = {
                os.path.abspath(c["folders"][0])
                for c in self._channels
                if len(c.get("folders", [])) == 1 and str(c["folders"][0]).strip()
            }

        shows: List[Dict[str, Any]] = []
        for entry in entries:
            if entry.startswith("."):
                continue
            full_path = os.path.join(target, entry)
            if not os.path.isdir(full_path):
                continue

            videos = scan_folder_videos(full_path)
            subfolder_count = 0
            try:
                for sub_entry in os.listdir(full_path):
                    if not sub_entry.startswith(".") and os.path.isdir(os.path.join(full_path, sub_entry)):
                        subfolder_count += 1
            except OSError:
                pass

            shows.append({
                "name": entry,
                "path": full_path,
                "video_count": len(videos),
                "subfolder_count": subfolder_count,
                "already_exists": os.path.abspath(full_path) in existing_single_folders,
            })

        return {
            "ok": True,
            "parent_path": target,
            "shows": shows,
            "total_subdirs": len(shows),
            "playable_subdirs": sum(1 for s in shows if s["video_count"] > 0),
        }

    def bulk_create_channels(
        self,
        items: List[Dict[str, Any]],
        mode: str = "sequential",
        aspect: str = "auto",
        start_number: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Create multiple single-folder channels in one batch (Quick Setup)."""
        if not isinstance(items, list) or not items:
            return {"ok": False, "error": "Please select at least one subfolder to create channels."}

        if mode not in ("sequential", "shuffle", "interleave"):
            mode = "sequential"
        if aspect not in ("auto", "4:3", "16:9"):
            aspect = "auto"

        now = time.time()
        created: List[Dict[str, Any]] = []

        with self._lock:
            if self.channels_path.exists():
                try:
                    backup_copy = self.channels_path.with_suffix(".json.bak")
                    shutil.copy2(self.channels_path, backup_copy)
                except OSError:
                    pass

            used_numbers = {int(c.get("number", -1)) for c in self._channels}
            existing_ids = {c.get("id") for c in self._channels}

            try:
                next_num = int(start_number) if start_number is not None else 1
                if next_num < 1:
                    next_num = 1
            except (TypeError, ValueError):
                next_num = 1

            for idx, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                folder = str(item.get("path") or item.get("folder") or "").strip()
                if not folder or not os.path.isdir(folder):
                    continue
                folder = os.path.abspath(folder)
                name = str(item.get("name") or Path(folder).name).strip() or Path(folder).name

                chosen_num = None
                if item.get("number") is not None:
                    try:
                        req_num = int(item.get("number"))
                        if req_num >= 1 and req_num not in used_numbers:
                            chosen_num = req_num
                    except (TypeError, ValueError):
                        pass

                if chosen_num is None:
                    while next_num in used_numbers:
                        next_num += 1
                    chosen_num = next_num
                    next_num += 1

                used_numbers.add(chosen_num)

                base_id = f"ch-{int(now * 1000)}-{idx + 1}"
                ch_id = base_id
                suffix = 1
                while ch_id in existing_ids:
                    ch_id = f"{base_id}-{suffix}"
                    suffix += 1
                existing_ids.add(ch_id)

                new_ch = {
                    "id": ch_id,
                    "number": chosen_num,
                    "name": name,
                    "folders": [folder],
                    "mode": mode,
                    "epoch": now,
                    "aspect": aspect,
                }
                self._channels.append(new_ch)
                self._playlist_memo.pop(ch_id, None)
                created.append(dict(new_ch))

            if not created:
                return {"ok": False, "error": "No valid show folders were selected."}

            self._save()

        # Probe all uncached videos across all new channels in one parallel batch
        all_video_paths: List[str] = []
        for ch in created:
            all_video_paths.extend(scan_folder_videos(ch["folders"][0]))
        if all_video_paths:
            self.cache.get_durations(all_video_paths)

        for ch in created:
            playlist = self.build_playlist(ch, force_refresh=True)
            ch["video_count"] = len(playlist)
            ch["total_duration"] = sum(item["duration"] for item in playlist)

        return {
            "ok": True,
            "created_count": len(created),
            "channels": created,
        }

    def delete_channel(self, channel_id: str) -> bool:
        with self._lock:
            before = len(self._channels)
            self._channels = [c for c in self._channels if c["id"] != channel_id]
            self._playlist_memo.pop(channel_id, None)
            if len(self._channels) != before:
                self._save()
                return True
        return False

    def clean_missing_channels(self, dry_run: bool = False) -> Dict[str, Any]:
        """Remove channels whose folders no longer exist on disk, and prune dead folders from multi-folder channels."""
        removed_channels: List[Dict[str, Any]] = []
        pruned_channels: List[Dict[str, Any]] = []
        kept_channels: List[Dict[str, Any]] = []

        with self._lock:
            for c in self._channels:
                folders = [str(f).strip() for f in c.get("folders", []) if str(f).strip()]
                existing_folders = [f for f in folders if os.path.isdir(f)]
                missing_folders = [f for f in folders if not os.path.isdir(f)]

                if not existing_folders:
                    removed_channels.append({
                        "id": c.get("id"),
                        "number": c.get("number"),
                        "name": c.get("name"),
                        "missing_folders": missing_folders,
                    })
                    continue

                if missing_folders:
                    pruned_channels.append({
                        "id": c.get("id"),
                        "number": c.get("number"),
                        "name": c.get("name"),
                        "missing_folders": missing_folders,
                    })
                    if not dry_run:
                        c["folders"] = existing_folders
                        self._playlist_memo.pop(c.get("id"), None)

                kept_channels.append(c)

            if not dry_run and (removed_channels or pruned_channels):
                if self.channels_path.exists():
                    try:
                        backup_copy = self.channels_path.with_suffix(".json.bak")
                        shutil.copy2(self.channels_path, backup_copy)
                    except OSError:
                        pass

                for rc in removed_channels:
                    self._playlist_memo.pop(rc.get("id"), None)
                self._channels = kept_channels
                self._save()

            remaining_count = len(kept_channels)

        return {
            "ok": True,
            "dry_run": dry_run,
            "removed_count": len(removed_channels),
            "removed_channels": removed_channels,
            "pruned_count": len(pruned_channels),
            "pruned_channels": pruned_channels,
            "remaining_count": remaining_count,
        }

    def clear_all_channels(self) -> Dict[str, Any]:
        """Clear every configured channel (Start Over), saving a .json.bak safety copy first."""
        with self._lock:
            cleared_count = len(self._channels)
            if self.channels_path.exists() and cleared_count > 0:
                try:
                    backup_copy = self.channels_path.with_suffix(".json.bak")
                    shutil.copy2(self.channels_path, backup_copy)
                except OSError:
                    pass

            self._channels = []
            self._playlist_memo.clear()
            self._save()

        return {
            "ok": True,
            "cleared_count": cleared_count,
        }

    def restart_channel(self, channel_id: str) -> Optional[Dict[str, Any]]:
        """Reset epoch to right now so Season 1 Episode 1 starts immediately."""
        with self._lock:
            for c in self._channels:
                if c["id"] == channel_id:
                    c["epoch"] = time.time()
                    self._save()
                    return dict(c)
        return None

    def export_channels(self) -> Dict[str, Any]:
        """Return a versioned backup payload of all configured channels."""
        with self._lock:
            channels_copy = [
                {
                    "id": c.get("id"),
                    "number": c.get("number"),
                    "name": c.get("name"),
                    "folders": list(c.get("folders", [])),
                    "mode": c.get("mode", "sequential"),
                    "epoch": c.get("epoch", time.time()),
                    "aspect": c.get("aspect", "auto"),
                }
                for c in self._channels
            ]
        return {
            "app": "RetroTV",
            "version": 1,
            "exported_at": datetime.now().isoformat(timespec="seconds"),
            "channels": channels_copy,
        }

    def import_channels(self, raw_data: Any, mode: str = "replace") -> Dict[str, Any]:
        """Validate and restore channels from a backup payload ('replace' or 'merge')."""
        if mode not in ("replace", "merge"):
            return {"ok": False, "error": f"Invalid restore mode: {mode}"}

        if isinstance(raw_data, list):
            raw_channels = raw_data
        elif isinstance(raw_data, dict) and isinstance(raw_data.get("channels"), list):
            raw_channels = raw_data["channels"]
        else:
            return {
                "ok": False,
                "error": "Invalid backup format: expected a RetroTV backup JSON with a 'channels' list.",
            }

        normalized: List[Dict[str, Any]] = []
        seen_ids = set()
        now = time.time()

        for idx, item in enumerate(raw_channels):
            if not isinstance(item, dict):
                continue

            raw_folders = item.get("folders", [])
            if not isinstance(raw_folders, list):
                continue
            folders = [str(p).strip() for p in raw_folders if str(p).strip()]
            if not folders:
                continue

            try:
                number = int(item.get("number", idx + 1))
                if number < 1:
                    number = idx + 1
            except (TypeError, ValueError):
                number = idx + 1

            name = str(item.get("name", f"Channel {number}")).strip() or f"Channel {number}"

            play_mode = item.get("mode", "sequential")
            if play_mode not in ("sequential", "shuffle", "interleave"):
                play_mode = "sequential"

            aspect = item.get("aspect", "auto")
            if aspect not in ("auto", "4:3", "16:9"):
                aspect = "auto"

            try:
                epoch = float(item.get("epoch", now))
            except (TypeError, ValueError):
                epoch = now

            ch_id = str(item.get("id", "")).strip()
            if not ch_id or ch_id in seen_ids:
                ch_id = f"ch-{int(now * 1000)}-{idx + 1}"
            seen_ids.add(ch_id)

            normalized.append({
                "id": ch_id,
                "number": number,
                "name": name,
                "folders": folders,
                "mode": play_mode,
                "epoch": epoch,
                "aspect": aspect,
            })

        if not normalized:
            return {
                "ok": False,
                "error": "No valid channels found in the backup file.",
            }

        with self._lock:
            # Save a safety copy of current channels.json before modifying
            if self.channels_path.exists():
                try:
                    backup_copy = self.channels_path.with_suffix(".json.bak")
                    shutil.copy2(self.channels_path, backup_copy)
                except OSError:
                    pass

            if mode == "replace":
                self._channels = normalized
                restored_count = len(normalized)
                skipped_count = 0
                added_channels = normalized
            else:
                existing_ids = {c.get("id") for c in self._channels}
                existing_sigs = {
                    (int(c.get("number", -1)), str(c.get("name", "")).lower(), tuple(c.get("folders", [])))
                    for c in self._channels
                }
                added_channels = []
                skipped_count = 0
                for ch in normalized:
                    sig = (ch["number"], ch["name"].lower(), tuple(ch["folders"]))
                    if ch["id"] in existing_ids or sig in existing_sigs:
                        skipped_count += 1
                        continue
                    self._channels.append(ch)
                    existing_ids.add(ch["id"])
                    existing_sigs.add(sig)
                    added_channels.append(ch)
                restored_count = len(added_channels)

            self._playlist_memo.clear()
            self._save()
            total_channels = len(self._channels)

        missing_folder_channels = sum(
            1
            for ch in added_channels
            if any(not os.path.isdir(folder) for folder in ch["folders"])
        )

        return {
            "ok": True,
            "mode": mode,
            "restored_count": restored_count,
            "skipped_count": skipped_count,
            "total_channels": total_channels,
            "missing_folder_channels": missing_folder_channels,
        }

    def build_playlist(self, channel: Dict[str, Any], force_refresh: bool = False) -> List[Dict[str, Any]]:
        """Build ordered list of {path, title, duration, show} for a channel."""
        ch_id = channel["id"]
        now = time.time()

        if not force_refresh and ch_id in self._playlist_memo:
            cached_at, cached_list = self._playlist_memo[ch_id]
            if now - cached_at < 30.0:
                return cached_list

        folders = channel.get("folders", [])
        mode = channel.get("mode", "sequential")

        per_folder: List[Tuple[str, List[str]]] = []
        all_paths: List[str] = []
        for folder in folders:
            vids = scan_folder_videos(folder)
            if vids:
                show_name = Path(folder).name
                per_folder.append((show_name, vids))
                all_paths.extend(vids)

        if not all_paths:
            self._playlist_memo[ch_id] = (now, [])
            return []

        durations = self.cache.get_durations(all_paths)

        ordered_items: List[Dict[str, Any]] = []
        if mode == "interleave" and len(per_folder) > 1:
            # Round-robin across folders, advancing each show sequentially
            queues = [
                [(show, p) for p in vids if p in durations]
                for show, vids in per_folder
            ]
            max_len = max((len(q) for q in queues), default=0)
            for idx in range(max_len):
                for q in queues:
                    if q:
                        show, p = q[idx % len(q)]
                        ordered_items.append({
                            "path": p,
                            "title": clean_episode_title(p),
                            "show": show,
                            "duration": durations[p],
                        })
        else:
            for show, vids in per_folder:
                for p in vids:
                    if p in durations:
                        ordered_items.append({
                            "path": p,
                            "title": clean_episode_title(p),
                            "show": show,
                            "duration": durations[p],
                        })

            if mode == "shuffle" and len(ordered_items) > 1:
                seed_str = f"{ch_id}:{int(channel.get('epoch', 0))}"
                seed_int = int(hashlib.sha256(seed_str.encode()).hexdigest()[:12], 16)
                rng = random.Random(seed_int)
                rng.shuffle(ordered_items)

        self._playlist_memo[ch_id] = (now, ordered_items)
        return ordered_items

    def get_live_state(self, channel: Dict[str, Any], now: Optional[float] = None, upcoming_count: int = 12) -> Dict[str, Any]:
        """Compute what is airing RIGHT NOW on this channel, exact seek offset, and upcoming schedule."""
        now = now if now is not None else time.time()
        playlist = self.build_playlist(channel)
        if not playlist:
            return {
                "has_media": False,
                "video_count": 0,
                "total_duration": 0,
                "now_playing": None,
                "upcoming": [],
                "error": "No playable videos found in the selected folder(s). Check that the drive is mounted.",
            }

        total_duration = sum(item["duration"] for item in playlist)
        epoch = float(channel.get("epoch", now))
        elapsed = (now - epoch) % total_duration

        acc = 0.0
        cur_idx = 0
        offset = 0.0
        for idx, item in enumerate(playlist):
            if acc + item["duration"] > elapsed:
                cur_idx = idx
                offset = elapsed - acc
                break
            acc += item["duration"]

        cur_item = playlist[cur_idx]
        started_at = now - offset
        ends_at = started_at + cur_item["duration"]

        upcoming = []
        cursor_time = ends_at
        for step in range(1, min(upcoming_count + 1, len(playlist) + 1)):
            nxt = playlist[(cur_idx + step) % len(playlist)]
            upcoming.append({
                "title": nxt["title"],
                "show": nxt["show"],
                "duration": nxt["duration"],
                "start_time": cursor_time,
                "end_time": cursor_time + nxt["duration"],
            })
            cursor_time += nxt["duration"]

        return {
            "has_media": True,
            "video_count": len(playlist),
            "total_duration": total_duration,
            "now_playing": {
                "path": cur_item["path"],
                "title": cur_item["title"],
                "show": cur_item["show"],
                "duration": cur_item["duration"],
                "offset": offset,
                "remaining": max(0.0, cur_item["duration"] - offset),
                "started_at": started_at,
                "ends_at": ends_at,
                "index": cur_idx,
            },
            "upcoming": upcoming,
        }


class MpvPlayer:
    """Controls a single persistent mpv window via Unix IPC socket."""

    def __init__(self, store: ChannelStore, api_port: int = 4250):
        self.store = store
        self.api_port = api_port
        self.socket_path = MPV_SOCKET
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self.current_channel_id: Optional[str] = None
        self._stop_watcher = threading.Event()
        self._watcher_thread: Optional[threading.Thread] = None
        self._lua_script = PROJECT_DIR / "mpv_remote.lua"
        self._write_lua_helper()

    def _write_lua_helper(self):
        """Write a tiny mpv Lua script so keyboard/FLIRC keys inside mpv surf channels directly."""
        lua_code = f"""
local mp = require 'mp'
local utils = require 'mp.utils'

local function post_api(path)
    mp.command_native_async({{
        name = "subprocess",
        playback_only = false,
        capture_stdout = false,
        args = {{"curl", "-s", "-X", "POST", "http://127.0.0.1:{self.api_port}" .. path}}
    }}, function() end)
end

mp.add_key_binding("PGUP", "retrotv-ch-up", function() post_api("/api/player/next") end)
mp.add_key_binding("PGDWN", "retrotv-ch-down", function() post_api("/api/player/prev") end)
mp.add_key_binding("UP", "retrotv-ch-up-arrow", function() post_api("/api/player/next") end)
mp.add_key_binding("DOWN", "retrotv-ch-down-arrow", function() post_api("/api/player/prev") end)
mp.add_key_binding("i", "retrotv-info", function() post_api("/api/player/osd") end)
"""
        try:
            with open(self._lua_script, "w", encoding="utf-8") as f:
                f.write(lua_code.strip() + "\n")
        except Exception:
            pass

    def is_running(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        return False

    def start(self, fullscreen: bool = True) -> bool:
        with self._lock:
            if self.is_running():
                return True

            if os.path.exists(self.socket_path):
                try:
                    os.remove(self.socket_path)
                except OSError:
                    pass

            cmd = [
                "mpv",
                f"--input-ipc-server={self.socket_path}",
                "--idle=yes",
                "--force-window=yes",
                "--keep-open=no",
                "--osc=yes",
                "--osd-font-size=32",
                "--osd-border-size=2.5",
                "--osd-align-x=left",
                "--osd-align-y=top",
                "--osd-margin-x=28",
                "--osd-margin-y=24",
                "--title=RetroTV",
                f"--script={str(self._lua_script)}",
            ]
            if fullscreen:
                cmd.append("--fs")

            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        # Wait up to 3 seconds for IPC socket to appear
        for _ in range(30):
            if os.path.exists(self.socket_path):
                break
            time.sleep(0.1)

        self._start_watcher()
        return os.path.exists(self.socket_path)

    def stop(self):
        self._stop_watcher.set()
        with self._lock:
            self.current_channel_id = None
            if self._proc and self._proc.poll() is None:
                try:
                    self._send_ipc(["quit"])
                    self._proc.wait(timeout=2)
                except Exception:
                    try:
                        self._proc.terminate()
                        self._proc.wait(timeout=1)
                    except Exception:
                        self._proc.kill()
            self._proc = None
            if os.path.exists(self.socket_path):
                try:
                    os.remove(self.socket_path)
                except OSError:
                    pass

    def _send_ipc(self, command: List[Any]) -> Optional[Dict[str, Any]]:
        if not os.path.exists(self.socket_path):
            return None
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(1.5)
            sock.connect(self.socket_path)
            payload = (json.dumps({"command": command}) + "\n").encode("utf-8")
            sock.sendall(payload)
            raw = sock.recv(4096).decode("utf-8", errors="ignore")
            sock.close()
            for line in raw.splitlines():
                if line.strip():
                    return json.loads(line)
        except Exception:
            return None
        return None

    def get_property(self, prop: str) -> Any:
        resp = self._send_ipc(["get_property", prop])
        if resp and resp.get("error") == "success":
            return resp.get("data")
        return None

    def show_osd(self, channel: Optional[Dict[str, Any]] = None, title: Optional[str] = None, duration_ms: int = 4500):
        if channel is None and self.current_channel_id:
            channel = self.store.get_channel(self.current_channel_id)
        if not channel:
            return
        if title is None:
            state = self.store.get_live_state(channel)
            title = state["now_playing"]["title"] if state.get("now_playing") else "No Signal"
        ch_num = str(channel.get("number", 1)).zfill(2)
        text = f"CH {ch_num}  •  {channel.get('name', 'TV')}\n{title}"
        self._send_ipc(["show-text", text, duration_ms])

    def tune(self, channel_id: str) -> Dict[str, Any]:
        channel = self.store.get_channel(channel_id)
        if not channel:
            return {"ok": False, "error": "Channel not found"}

        state = self.store.get_live_state(channel)
        if not state["has_media"]:
            return {"ok": False, "error": state.get("error", "No playable videos in channel")}

        if not self.is_running():
            if not self.start():
                return {"ok": False, "error": "Could not start mpv player"}

        now_playing = state["now_playing"]
        self.current_channel_id = channel["id"]

        # Set aspect ratio override
        aspect = channel.get("aspect", "auto")
        if aspect == "4:3":
            self._send_ipc(["set_property", "video-aspect-override", "4:3"])
        elif aspect == "16:9":
            self._send_ipc(["set_property", "video-aspect-override", "16:9"])
        else:
            self._send_ipc(["set_property", "video-aspect-override", "-1"])

        # Load file directly at the exact live broadcast offset
        offset = max(0.0, float(now_playing["offset"]))
        resp = self._send_ipc(["loadfile", now_playing["path"], "replace", -1, f"start={offset:.2f}"])
        if not resp or resp.get("error") != "success":
            # Fallback for older mpv versions without index arg
            self._send_ipc(["loadfile", now_playing["path"], "replace", f"start={offset:.2f}"])

        self.show_osd(channel, now_playing["title"])
        return {"ok": True, "channel": channel, "now_playing": now_playing}

    def step_channel(self, direction: int) -> Dict[str, Any]:
        channels = self.store.list_channels()
        if not channels:
            return {"ok": False, "error": "No channels configured"}

        idx = 0
        if self.current_channel_id:
            for i, c in enumerate(channels):
                if c["id"] == self.current_channel_id:
                    idx = (i + direction) % len(channels)
                    break
        return self.tune(channels[idx]["id"])

    def set_volume(self, action: str) -> Dict[str, Any]:
        if not self.is_running():
            return {"ok": False, "error": "Player not running"}
        if action == "up":
            self._send_ipc(["add", "volume", 5])
        elif action == "down":
            self._send_ipc(["add", "volume", -5])
        elif action == "mute":
            self._send_ipc(["cycle", "mute"])
        vol = self.get_property("volume")
        muted = self.get_property("mute")
        return {"ok": True, "volume": vol, "mute": muted}

    def toggle_fullscreen(self) -> Dict[str, Any]:
        if not self.is_running():
            return {"ok": False, "error": "Player not running"}
        self._send_ipc(["cycle", "fullscreen"])
        return {"ok": True, "fullscreen": self.get_property("fullscreen")}

    def status(self) -> Dict[str, Any]:
        running = self.is_running()
        ch = self.store.get_channel(self.current_channel_id) if (running and self.current_channel_id) else None
        live = self.store.get_live_state(ch, upcoming_count=3) if ch else None
        return {
            "running": running,
            "channel_id": ch["id"] if ch else None,
            "channel_number": ch["number"] if ch else None,
            "channel_name": ch["name"] if ch else None,
            "now_playing": live["now_playing"] if (live and live["has_media"]) else None,
            "volume": self.get_property("volume") if running else None,
            "mute": self.get_property("mute") if running else False,
            "fullscreen": self.get_property("fullscreen") if running else False,
        }

    def _start_watcher(self):
        if self._watcher_thread and self._watcher_thread.is_alive():
            return
        self._stop_watcher.clear()
        self._watcher_thread = threading.Thread(target=self._watch_loop, daemon=True)
        self._watcher_thread.start()

    def _watch_loop(self):
        """Continuously checks if mpv finished the current episode and queues the next live episode."""
        while not self._stop_watcher.is_set():
            time.sleep(1.0)
            if not self.is_running():
                continue
            if not self.current_channel_id:
                continue
            idle = self.get_property("idle-active")
            if idle is True:
                ch = self.store.get_channel(self.current_channel_id)
                if ch:
                    # Slight nudge forward to land cleanly on the next episode
                    state = self.store.get_live_state(ch, now=time.time() + 0.5)
                    if state["has_media"]:
                        np = state["now_playing"]
                        offset = max(0.0, float(np["offset"]))
                        self._send_ipc(["loadfile", np["path"], "replace", -1, f"start={offset:.2f}"])
                        self.show_osd(ch, np["title"], duration_ms=3500)
