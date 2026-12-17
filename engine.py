#!/usr/bin/env python3
"""
RetroTV Core Engine
- Live broadcast clock math (schedules NEVER expire)
- Fast parallel ffprobe duration cache
- Direct mpv IPC controller (no SQLite, no symlinks, no catalog rebuilds)
- Persistent settings (last channel, volume, audio normalization, commercials)
- Seamless episode pre-queuing, sleep timer, on-screen guide, and remote control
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
SETTINGS_FILE = PROJECT_DIR / "settings.json"
MPV_SOCKET = "/tmp/retrotv_mpv.sock"

DEFAULT_SETTINGS: Dict[str, Any] = {
    "last_channel_id": None,
    "previous_channel_id": None,
    "volume": 100,
    "mute": False,
    "normalize_audio": True,
    "last_browse_path": None,
    "commercials_folder": "",
    "commercials_per_break": 0,
}

# Patterns commonly found in scene/release folder & file names
_RELEASE_CUT_RE = re.compile(
    r"(?:^|[\s._\-\(\[])("
    r"2160p|1080p|720p|480p|576p|4k|uhd|"
    r"web[\s.\-]?dl|web[\s.\-]?rip|webrip|bluray|blu[\s.\-]?ray|bdrip|brrip|dvdrip|hdtv|hdrip|remux|"
    r"x264|x265|h[\s.\-]?264|h[\s.\-]?265|hevc|av1|xvid|divx|"
    r"10bit|8bit|hdr10|hdr|dv|"
    r"aac|eac3|ac3|ddp\d|dts|flac|mp3|atmos|"
    r"amzn|nf|netflix|hulu|dsnp|atvp|hmax|pcok|"
    r"complete|proper|repack|internal|extended|uncut|unrated|directors[\s.\-]?cut"
    r")(?=$|[\s._\-\)\]])",
    re.IGNORECASE,
)
_BRACKET_TAG_RE = re.compile(r"\[[^\]]*\]")
_PAREN_CRUFT_RE = re.compile(
    r"\((?![12]\d{3}\))[^)]*(?:1080p|720p|480p|2160p|web|bluray|dvd|x264|x265|hevc|10bit|aac|ac3|eac3|hdtv|rip|amzn|complete)[^)]*\)",
    re.IGNORECASE,
)
_SEASON_TAG_RE = re.compile(
    r"(?:^|\s)(?:season\s*\d+(?:\s*-\s*\d+)?|s\d{1,2}(?:-s?\d{1,2})?)(?=$|\s)",
    re.IGNORECASE,
)
_TRAILING_GROUP_RE = re.compile(r"-[A-Za-z0-9]{2,18}$")


def natural_sort_key(text: str) -> List[Any]:
    """Sort strings naturally so Season 2 comes before Season 10 and S01E02 before S01E10."""
    parts = re.split(r"(\d+)", text.lower())
    return [int(p) if p.isdigit() else p for p in parts]


def _normalize_punctuation(text: str) -> str:
    # Replace full-width colon / unicode dashes cleanly
    text = text.replace("\uff1a", ": ").replace("\u2013", "-").replace("\u2014", "-")
    # Remove bracketed release group tags like [TGx], [UTR]
    text = _BRACKET_TAG_RE.sub(" ", text)
    # Remove parenthesized technical metadata while preserving (1985) years
    text = _PAREN_CRUFT_RE.sub(" ", text)
    return text


def clean_show_name(raw_name: str) -> str:
    """Turn a messy folder name into a clean TV channel/show name."""
    original = str(raw_name or "").strip()
    if not original:
        return "My Channel"

    name = _normalize_punctuation(original)
    has_dots_only = "." in name and " " not in name

    # Replace dots and underscores with spaces (preserve initials like H.H when spaces already exist)
    if has_dots_only:
        name = re.sub(r"[._]+", " ", name)
    else:
        name = re.sub(r"_+", " ", name)
        name = re.sub(r"(?<!\b[A-Za-z])\.(?!\s*[A-Za-z]\b)", " ", name)

    # Cut at first technical release tag (720p, WEBRip, x264, COMPLETE, etc.)
    m = _RELEASE_CUT_RE.search(name)
    if m and m.start() >= 3:
        name = name[:m.start()]

    # Remove trailing Season 1 / S01 tags from channel names
    name = _SEASON_TAG_RE.sub(" ", name)
    name = _TRAILING_GROUP_RE.sub("", name.strip())
    name = re.sub(r"\(\s*\)", "", name)
    name = re.sub(r"[\s\-–—.]+$", "", name)
    name = re.sub(r"\s+", " ", name).strip()

    # If the result is entirely lowercase (e.g. "apollo 1 destination moon 2025"), title-case it
    if name and name == name.lower():
        name = " ".join(w.capitalize() if not w.isdigit() else w for w in name.split())

    return name or original


def clean_episode_title(filepath: str) -> str:
    """Turn a video filename into a clean human-readable episode title."""
    stem = Path(filepath).stem
    name = _normalize_punctuation(stem)
    name = re.sub(r"[._]+", " ", name)

    # Strip technical release tags while keeping S01E02 and episode title intact
    m = _RELEASE_CUT_RE.search(name)
    if m and m.start() >= 3:
        name = name[:m.start()]

    name = _TRAILING_GROUP_RE.sub("", name.strip())
    name = re.sub(r"\(\s*\)", "", name)
    name = re.sub(r"[\s\-–—.]+$", "", name)
    name = re.sub(r"\s+", " ", name).strip()

    if name and name == name.lower():
        name = " ".join(w.capitalize() if not w.isdigit() else w for w in name.split())

    return name or stem


def probe_duration(filepath: str) -> float:
    """Return video duration in seconds using ffprobe, or 0.0 if unreadable."""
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


class SettingsStore:
    """Thread-safe persistent JSON store for RetroTV preferences and player memory."""

    def __init__(self, settings_path: Path = SETTINGS_FILE):
        self.settings_path = settings_path
        self._lock = threading.Lock()
        self._data: Dict[str, Any] = dict(DEFAULT_SETTINGS)
        self._load()

    def _load(self):
        if self.settings_path.exists():
            try:
                with open(self.settings_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    for k, v in DEFAULT_SETTINGS.items():
                        self._data[k] = raw.get(k, v)
            except Exception:
                self._data = dict(DEFAULT_SETTINGS)

    def _save(self):
        tmp = self.settings_path.with_suffix(".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._data, f, indent=2)
            os.replace(tmp, self.settings_path)
        except Exception:
            pass

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._data.get(key, default)

    def get_all(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._data)

    def update(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            changed = False
            for k, v in patch.items():
                if k in DEFAULT_SETTINGS and self._data.get(k) != v:
                    self._data[k] = v
                    changed = True
            if changed or not self.settings_path.exists():
                self._save()
            return dict(self._data)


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

    def __init__(
        self,
        channels_path: Path = CHANNELS_FILE,
        cache: Optional[DurationCache] = None,
        settings: Optional[SettingsStore] = None,
    ):
        self.channels_path = channels_path
        self.cache = cache or DurationCache()
        self.settings = settings or SettingsStore()
        self._lock = threading.Lock()
        self._channels: List[Dict[str, Any]] = []
        self._playlist_memo: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
        self._load()

    def invalidate_cache(self, channel_id: Optional[str] = None):
        with self._lock:
            if channel_id:
                self._playlist_memo.pop(channel_id, None)
            else:
                self._playlist_memo.clear()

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
                    "subtitles": "auto",
                    "commercials": "global",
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
        try:
            number = int(payload.get("number", 1))
        except (TypeError, ValueError):
            raise ValueError("Channel number must be a valid integer.")
        if number < 1 or number > 999:
            raise ValueError("Channel number must be between 1 and 999.")

        name = str(payload.get("name", f"Channel {number}")).strip() or f"Channel {number}"
        folders = [str(p).strip() for p in payload.get("folders", []) if str(p).strip()]
        mode = payload.get("mode", "sequential")
        if mode not in ("sequential", "shuffle", "interleave"):
            mode = "sequential"
        aspect = payload.get("aspect", "auto")
        if aspect not in ("auto", "4:3", "16:9"):
            aspect = "auto"
        subtitles = payload.get("subtitles", "auto")
        if subtitles not in ("auto", "on", "off"):
            subtitles = "auto"
        commercials = payload.get("commercials", "global")
        if commercials not in ("global", "off", "custom"):
            commercials = "global"
        commercials_folder = str(payload.get("commercials_folder", "") or "").strip()
        try:
            commercials_per_break = max(0, min(5, int(payload.get("commercials_per_break", 1))))
        except (TypeError, ValueError):
            commercials_per_break = 1

        with self._lock:
            # Prevent duplicate channel numbers
            for other in self._channels:
                if other["id"] != ch_id and int(other.get("number", -1)) == number:
                    raise ValueError(
                        f"Channel #{number} is already used by \"{other.get('name', 'another channel')}\". "
                        f"Please pick a different channel number."
                    )

            existing = next((c for c in self._channels if c["id"] == ch_id), None) if ch_id else None
            if existing:
                existing["number"] = number
                existing["name"] = name
                existing["folders"] = folders
                existing["mode"] = mode
                existing["aspect"] = aspect
                existing["subtitles"] = subtitles
                existing["commercials"] = commercials
                if commercials == "custom":
                    existing["commercials_folder"] = commercials_folder
                    existing["commercials_per_break"] = commercials_per_break
                else:
                    existing.pop("commercials_folder", None)
                    existing.pop("commercials_per_break", None)
                if payload.get("reset_epoch"):
                    existing["epoch"] = time.time()
                result = dict(existing)
            else:
                new_id = f"ch-{int(time.time() * 1000)}"
                new_ch: Dict[str, Any] = {
                    "id": new_id,
                    "number": number,
                    "name": name,
                    "folders": folders,
                    "mode": mode,
                    "epoch": time.time(),
                    "aspect": aspect,
                    "subtitles": subtitles,
                    "commercials": commercials,
                }
                if commercials == "custom":
                    new_ch["commercials_folder"] = commercials_folder
                    new_ch["commercials_per_break"] = commercials_per_break
                self._channels.append(new_ch)
                result = dict(new_ch)

            self._playlist_memo.pop(result["id"], None)
            self._save()

        # Immediately probe durations so the user gets instant feedback
        playlist = self.build_playlist(result, force_refresh=True)
        main_items = [item for item in playlist if not item.get("is_bumper")]
        result["video_count"] = len(main_items)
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
                "name": clean_show_name(entry),
                "folder_name": entry,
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
                name = str(item.get("name") or clean_show_name(Path(folder).name)).strip() or clean_show_name(Path(folder).name)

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
                    "subtitles": "auto",
                    "commercials": "global",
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
            main_items = [item for item in playlist if not item.get("is_bumper")]
            ch["video_count"] = len(main_items)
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
                    self._playlist_memo.pop(channel_id, None)
                    self._save()
                    return dict(c)
        return None

    def export_channels(self) -> Dict[str, Any]:
        """Return a versioned backup payload of all configured channels."""
        with self._lock:
            channels_copy = []
            for c in self._channels:
                item = {
                    "id": c.get("id"),
                    "number": c.get("number"),
                    "name": c.get("name"),
                    "folders": list(c.get("folders", [])),
                    "mode": c.get("mode", "sequential"),
                    "epoch": c.get("epoch", time.time()),
                    "aspect": c.get("aspect", "auto"),
                    "subtitles": c.get("subtitles", "auto"),
                    "commercials": c.get("commercials", "global"),
                }
                if c.get("commercials") == "custom":
                    item["commercials_folder"] = c.get("commercials_folder", "")
                    item["commercials_per_break"] = c.get("commercials_per_break", 1)
                channels_copy.append(item)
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

            subtitles = item.get("subtitles", "auto")
            if subtitles not in ("auto", "on", "off"):
                subtitles = "auto"

            commercials = item.get("commercials", "global")
            if commercials not in ("global", "off", "custom"):
                commercials = "global"

            try:
                epoch = float(item.get("epoch", now))
            except (TypeError, ValueError):
                epoch = now

            ch_id = str(item.get("id", "")).strip()
            if not ch_id or ch_id in seen_ids:
                ch_id = f"ch-{int(now * 1000)}-{idx + 1}"
            seen_ids.add(ch_id)

            norm_ch: Dict[str, Any] = {
                "id": ch_id,
                "number": number,
                "name": name,
                "folders": folders,
                "mode": play_mode,
                "epoch": epoch,
                "aspect": aspect,
                "subtitles": subtitles,
                "commercials": commercials,
            }
            if commercials == "custom":
                norm_ch["commercials_folder"] = str(item.get("commercials_folder", "") or "").strip()
                try:
                    norm_ch["commercials_per_break"] = max(0, min(5, int(item.get("commercials_per_break", 1))))
                except (TypeError, ValueError):
                    norm_ch["commercials_per_break"] = 1
            normalized.append(norm_ch)

        if not normalized:
            return {
                "ok": False,
                "error": "No valid channels found in the backup file.",
            }

        with self._lock:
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

    def _get_commercials_config(self, channel: Dict[str, Any]) -> Tuple[str, int]:
        mode = channel.get("commercials", "global")
        if mode == "off":
            return "", 0
        if mode == "custom":
            folder = str(channel.get("commercials_folder", "") or "").strip()
            count = int(channel.get("commercials_per_break", 0) or 0)
            return folder, max(0, min(5, count))
        # global
        folder = str(self.settings.get("commercials_folder", "") or "").strip()
        count = int(self.settings.get("commercials_per_break", 0) or 0)
        return folder, max(0, min(5, count))

    def build_playlist(self, channel: Dict[str, Any], force_refresh: bool = False) -> List[Dict[str, Any]]:
        """Build ordered list of {path, title, duration, show, is_bumper} for a channel."""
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
                show_name = clean_show_name(Path(folder).name)
                per_folder.append((show_name, vids))
                all_paths.extend(vids)

        if not all_paths:
            self._playlist_memo[ch_id] = (now, [])
            return []

        durations = self.cache.get_durations(all_paths)

        ordered_items: List[Dict[str, Any]] = []
        if mode == "interleave" and len(per_folder) > 1:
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
                            "is_bumper": False,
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
                            "is_bumper": False,
                        })

            if mode == "shuffle" and len(ordered_items) > 1:
                seed_str = f"{ch_id}:{int(channel.get('epoch', 0))}"
                seed_int = int(hashlib.sha256(seed_str.encode()).hexdigest()[:12], 16)
                rng = random.Random(seed_int)
                rng.shuffle(ordered_items)

        # Optionally interleave deterministic retro commercials / station bumpers
        comm_folder, comm_count = self._get_commercials_config(channel)
        if ordered_items and comm_folder and comm_count > 0 and os.path.isdir(comm_folder):
            bumper_paths = scan_folder_videos(comm_folder)
            if bumper_paths:
                bumper_durs = self.cache.get_durations(bumper_paths)
                bumpers = [
                    {
                        "path": bp,
                        "title": f"Commercial: {clean_episode_title(bp)}",
                        "show": "Commercial Break",
                        "duration": bumper_durs[bp],
                        "is_bumper": True,
                    }
                    for bp in bumper_paths
                    if bp in bumper_durs
                ]
                if bumpers:
                    seed_str = f"{ch_id}:{int(channel.get('epoch', 0))}:bumpers"
                    seed_int = int(hashlib.sha256(seed_str.encode()).hexdigest()[:12], 16)
                    rng = random.Random(seed_int)
                    shuffled_bumpers = list(bumpers)
                    rng.shuffle(shuffled_bumpers)

                    with_bumpers: List[Dict[str, Any]] = []
                    b_cursor = 0
                    per_break = min(comm_count, len(shuffled_bumpers))
                    for item in ordered_items:
                        with_bumpers.append(item)
                        for _ in range(per_break):
                            with_bumpers.append(shuffled_bumpers[b_cursor % len(shuffled_bumpers)])
                            b_cursor += 1
                    ordered_items = with_bumpers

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
                "next_item": None,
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

        next_idx = (cur_idx + 1) % len(playlist)
        next_raw = playlist[next_idx]
        next_item = {
            "path": next_raw["path"],
            "title": next_raw["title"],
            "show": next_raw["show"],
            "duration": next_raw["duration"],
            "is_bumper": bool(next_raw.get("is_bumper", False)),
            "index": next_idx,
        }

        upcoming = []
        cursor_time = ends_at
        max_steps = min(len(playlist) * 2, upcoming_count * 4)
        for step in range(1, max_steps + 1):
            nxt = playlist[(cur_idx + step) % len(playlist)]
            start_t = cursor_time
            end_t = cursor_time + nxt["duration"]
            cursor_time = end_t
            if nxt.get("is_bumper"):
                continue
            upcoming.append({
                "title": nxt["title"],
                "show": nxt["show"],
                "duration": nxt["duration"],
                "start_time": start_t,
                "end_time": end_t,
                "is_bumper": False,
            })
            if len(upcoming) >= upcoming_count:
                break

        main_video_count = sum(1 for item in playlist if not item.get("is_bumper"))

        return {
            "has_media": True,
            "video_count": main_video_count,
            "playlist_count": len(playlist),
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
                "is_bumper": bool(cur_item.get("is_bumper", False)),
            },
            "next_item": next_item,
            "upcoming": upcoming,
        }

    def get_guide_grid(self, hours: float = 3.0) -> Dict[str, Any]:
        """Build a cable-style TV Guide timeline across all channels for the next `hours` hours."""
        now = time.time()
        # Snap window start to the beginning of the current 30-minute slot
        window_start = now - (now % 1800)
        window_end = window_start + (hours * 3600)

        channels_out = []
        for ch in self.list_channels():
            playlist = self.build_playlist(ch)
            if not playlist:
                channels_out.append({
                    "id": ch["id"],
                    "number": ch["number"],
                    "name": ch["name"],
                    "has_media": False,
                    "programs": [],
                })
                continue

            total_duration = sum(item["duration"] for item in playlist)
            epoch = float(ch.get("epoch", now))
            elapsed = (window_start - epoch) % total_duration

            acc = 0.0
            idx = 0
            offset = 0.0
            for i, item in enumerate(playlist):
                if acc + item["duration"] > elapsed:
                    idx = i
                    offset = elapsed - acc
                    break
                acc += item["duration"]

            programs = []
            cursor = window_start - offset
            safety = 0
            while cursor < window_end and safety < 200:
                item = playlist[idx % len(playlist)]
                prog_start = cursor
                prog_end = cursor + item["duration"]
                cursor = prog_end
                idx += 1
                safety += 1

                if prog_end <= window_start:
                    continue
                if item.get("is_bumper") and item["duration"] < 120:
                    # Keep short commercials out of grid clutter (time still advances accurately)
                    continue

                programs.append({
                    "title": item["title"],
                    "show": item["show"],
                    "start_time": prog_start,
                    "end_time": prog_end,
                    "duration": item["duration"],
                    "is_now": prog_start <= now < prog_end,
                    "is_bumper": bool(item.get("is_bumper", False)),
                })

            channels_out.append({
                "id": ch["id"],
                "number": ch["number"],
                "name": ch["name"],
                "has_media": True,
                "programs": programs,
            })

        return {
            "now": now,
            "window_start": window_start,
            "window_end": window_end,
            "hours": hours,
            "channels": channels_out,
        }


class MpvPlayer:
    """Controls a single persistent mpv window via Unix IPC socket."""

    def __init__(self, store: ChannelStore, settings: Optional[SettingsStore] = None, api_port: int = 4250):
        self.store = store
        self.settings = settings or store.settings
        self.api_port = api_port
        self.socket_path = MPV_SOCKET
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self.current_channel_id: Optional[str] = None
        self.previous_channel_id: Optional[str] = self.settings.get("previous_channel_id")
        self._current_file_path: Optional[str] = None
        self._sleep_deadline: Optional[float] = None
        self._sleep_after_episode: bool = False
        self._sleep_warned: bool = False
        self._stop_watcher = threading.Event()
        self._watcher_thread: Optional[threading.Thread] = None
        self._lua_script = PROJECT_DIR / "mpv_remote.lua"
        self._write_lua_helper()

    def _write_lua_helper(self):
        """Write mpv Lua script for FLIRC/keyboard remote: surfing, number entry, recall, guide, audio/subs, sleep timer."""
        lua_code = f"""
local mp = require 'mp'

local function post_api(path, body)
    local args = {{"curl", "-s", "-X", "POST"}}
    if body then
        table.insert(args, "-H")
        table.insert(args, "Content-Type: application/json")
        table.insert(args, "-d")
        table.insert(args, body)
    end
    table.insert(args, "http://127.0.0.1:{self.api_port}" .. path)
    mp.command_native_async({{
        name = "subprocess",
        playback_only = false,
        capture_stdout = false,
        args = args
    }}, function() end)
end

-- Direct channel number entry buffer (e.g. type 1, 4 -> tunes to CH 14)
local digit_buf = ""
local digit_timer = nil

local function commit_digits()
    if digit_timer then
        digit_timer:kill()
        digit_timer = nil
    end
    local num = tonumber(digit_buf)
    digit_buf = ""
    if num and num >= 1 then
        post_api("/api/player/tune", '{{"number": ' .. num .. '}}')
    end
end

local function push_digit(d)
    if #digit_buf >= 3 then
        digit_buf = d
    else
        digit_buf = digit_buf .. d
    end
    mp.osd_message("CH " .. digit_buf .. "_", 1.5)
    if digit_timer then
        digit_timer:kill()
    end
    digit_timer = mp.add_timeout(1.3, commit_digits)
end

local function handle_enter()
    if #digit_buf > 0 then
        commit_digits()
        return
    end
    mp.commandv("cycle", "fullscreen")
    local fs = mp.get_property_bool("fullscreen", false)
    mp.osd_message(fs and "Fullscreen: ON" or "Fullscreen: OFF", 2.0)
end

local function toggle_fullscreen()
    mp.commandv("cycle", "fullscreen")
    local fs = mp.get_property_bool("fullscreen", false)
    mp.osd_message(fs and "Fullscreen: ON" or "Fullscreen: OFF", 2.0)
end

local function adjust_volume(delta)
    if mp.get_property_bool("mute", false) then
        mp.set_property_bool("mute", false)
    end
    mp.commandv("add", "volume", delta)
    local vol = math.floor((mp.get_property_number("volume", 100) or 100) + 0.5)
    mp.osd_message("Volume: " .. vol .. "%", 2.0)
end

local function toggle_mute()
    mp.commandv("cycle", "mute")
    local muted = mp.get_property_bool("mute", false)
    if muted then
        mp.osd_message("Muted", 2.0)
    else
        local vol = math.floor((mp.get_property_number("volume", 100) or 100) + 0.5)
        mp.osd_message("Volume: " .. vol .. "%", 2.0)
    end
end

-- Channel surfing
mp.add_forced_key_binding("PGUP", "retrotv-ch-up", function() post_api("/api/player/next") end)
mp.add_forced_key_binding("PGDWN", "retrotv-ch-down", function() post_api("/api/player/prev") end)
mp.add_forced_key_binding("UP", "retrotv-ch-up-arrow", function() post_api("/api/player/next") end)
mp.add_forced_key_binding("DOWN", "retrotv-ch-down-arrow", function() post_api("/api/player/prev") end)

-- Direct channel number entry (0-9 and Numpad 0-9)
for i = 0, 9 do
    local d = tostring(i)
    mp.add_forced_key_binding(d, "retrotv-digit-" .. d, function() push_digit(d) end)
    mp.add_forced_key_binding("KP" .. d, "retrotv-kp-digit-" .. d, function() push_digit(d) end)
end

-- Last Channel (Recall)
mp.add_forced_key_binding("BS", "retrotv-recall-bs", function() post_api("/api/player/recall") end)
mp.add_forced_key_binding("b", "retrotv-recall-b", function() post_api("/api/player/recall") end)
mp.add_forced_key_binding("B", "retrotv-recall-B", function() post_api("/api/player/recall") end)

-- On-Screen TV Guide
mp.add_forced_key_binding("g", "retrotv-guide-g", function() post_api("/api/player/guide-osd") end)
mp.add_forced_key_binding("G", "retrotv-guide-G", function() post_api("/api/player/guide-osd") end)

-- Subtitles & Audio Track Cycling
mp.add_forced_key_binding("s", "retrotv-sub-s", function() post_api("/api/player/subtitles") end)
mp.add_forced_key_binding("S", "retrotv-sub-S", function() post_api("/api/player/subtitles") end)
mp.add_forced_key_binding("a", "retrotv-audio-a", function() post_api("/api/player/audio") end)
mp.add_forced_key_binding("A", "retrotv-audio-A", function() post_api("/api/player/audio") end)

-- Sleep Timer Cycle
mp.add_forced_key_binding("t", "retrotv-sleep-t", function() post_api("/api/player/sleep/cycle") end)
mp.add_forced_key_binding("T", "retrotv-sleep-T", function() post_api("/api/player/sleep/cycle") end)

-- Fullscreen toggle (Enter commits digits first if typing a channel number)
mp.add_forced_key_binding("f", "retrotv-fs-f", toggle_fullscreen)
mp.add_forced_key_binding("F", "retrotv-fs-F", toggle_fullscreen)
mp.add_forced_key_binding("F11", "retrotv-fs-f11", toggle_fullscreen)
mp.add_forced_key_binding("ESC", "retrotv-fs-esc", toggle_fullscreen)
mp.add_forced_key_binding("ENTER", "retrotv-fs-enter", handle_enter)
mp.add_forced_key_binding("KP_ENTER", "retrotv-fs-kp-enter", handle_enter)
mp.add_forced_key_binding("TAB", "retrotv-fs-tab", toggle_fullscreen)
mp.add_forced_key_binding("\\\\", "retrotv-fs-bslash", toggle_fullscreen)

-- Volume Up (D-pad Right, Media Vol+, +, =, Numpad +, *)
mp.add_forced_key_binding("RIGHT", "retrotv-vol-up-right", function() adjust_volume(5) end, {{repeatable = true}})
mp.add_forced_key_binding("VOLUME_UP", "retrotv-vol-up-media", function() adjust_volume(5) end, {{repeatable = true}})
mp.add_forced_key_binding("+", "retrotv-vol-up-plus", function() adjust_volume(5) end, {{repeatable = true}})
mp.add_forced_key_binding("=", "retrotv-vol-up-eq", function() adjust_volume(5) end, {{repeatable = true}})
mp.add_forced_key_binding("KP_ADD", "retrotv-vol-up-kp", function() adjust_volume(5) end, {{repeatable = true}})
mp.add_forced_key_binding("*", "retrotv-vol-up-star", function() adjust_volume(5) end, {{repeatable = true}})

-- Volume Down (D-pad Left, Media Vol-, -, _, Numpad -, /)
mp.add_forced_key_binding("LEFT", "retrotv-vol-down-left", function() adjust_volume(-5) end, {{repeatable = true}})
mp.add_forced_key_binding("VOLUME_DOWN", "retrotv-vol-down-media", function() adjust_volume(-5) end, {{repeatable = true}})
mp.add_forced_key_binding("-", "retrotv-vol-down-minus", function() adjust_volume(-5) end, {{repeatable = true}})
mp.add_forced_key_binding("_", "retrotv-vol-down-under", function() adjust_volume(-5) end, {{repeatable = true}})
mp.add_forced_key_binding("KP_SUBTRACT", "retrotv-vol-down-kp", function() adjust_volume(-5) end, {{repeatable = true}})
mp.add_forced_key_binding("/", "retrotv-vol-down-slash", function() adjust_volume(-5) end, {{repeatable = true}})

-- Mute toggle (m, Media Mute, F8)
mp.add_forced_key_binding("m", "retrotv-mute-m", toggle_mute)
mp.add_forced_key_binding("M", "retrotv-mute-M", toggle_mute)
mp.add_forced_key_binding("MUTE", "retrotv-mute-media", toggle_mute)
mp.add_forced_key_binding("F8", "retrotv-mute-f8", toggle_mute)

-- Info OSD
mp.add_forced_key_binding("i", "retrotv-info", function() post_api("/api/player/osd") end)
mp.add_forced_key_binding("I", "retrotv-info-I", function() post_api("/api/player/osd") end)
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
            self._write_lua_helper()

            if os.path.exists(self.socket_path):
                try:
                    os.remove(self.socket_path)
                except OSError:
                    pass

            saved_vol = self.settings.get("volume", 100)
            saved_mute = bool(self.settings.get("mute", False))
            norm_audio = bool(self.settings.get("normalize_audio", True))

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
                f"--volume={saved_vol}",
                f"--script={str(self._lua_script)}",
            ]
            if saved_mute:
                cmd.append("--mute=yes")
            if norm_audio:
                cmd.append("--af=lavfi=[dynaudnorm=f=150:g=15]")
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
        # Save volume/mute before shutting down
        if self.is_running():
            vol = self.get_property("volume")
            muted = self.get_property("mute")
            patch: Dict[str, Any] = {}
            if vol is not None:
                patch["volume"] = int(round(float(vol)))
            if muted is not None:
                patch["mute"] = bool(muted)
            if patch:
                self.settings.update(patch)

        self._stop_watcher.set()
        self._sleep_deadline = None
        self._sleep_after_episode = False
        self._sleep_warned = False
        self._current_file_path = None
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
            raw = sock.recv(8192).decode("utf-8", errors="ignore")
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

    def set_normalize_audio(self, enabled: bool) -> Dict[str, Any]:
        self.settings.update({"normalize_audio": bool(enabled)})
        if self.is_running():
            if enabled:
                self._send_ipc(["af", "set", "lavfi=[dynaudnorm=f=150:g=15]"])
                self._send_ipc(["show-text", "Volume Normalization: ON", 2500])
            else:
                self._send_ipc(["af", "set", ""])
                self._send_ipc(["show-text", "Volume Normalization: OFF", 2500])
        return {"ok": True, "normalize_audio": bool(enabled)}

    def show_osd(self, channel: Optional[Dict[str, Any]] = None, title: Optional[str] = None, duration_ms: int = 4500):
        if channel is None and self.current_channel_id:
            channel = self.store.get_channel(self.current_channel_id)
        if not channel:
            return
        state = None
        if title is None:
            state = self.store.get_live_state(channel, upcoming_count=1)
            title = state["now_playing"]["title"] if state.get("now_playing") else "No Signal"
        ch_num = str(channel.get("number", 1)).zfill(2)
        lines = [f"CH {ch_num}  •  {channel.get('name', 'TV')}", title]
        if state and state.get("upcoming"):
            nxt = state["upcoming"][0]
            lines.append(f"Up Next: {nxt['title']}")
        st = self.get_sleep_timer_state()
        if st["active"]:
            lines.append(f"Sleep Timer: {st['label']}")
        self._send_ipc(["show-text", "\n".join(lines), duration_ms])

    def show_guide_osd(self, duration_ms: int = 7000) -> Dict[str, Any]:
        if not self.is_running():
            return {"ok": False, "error": "Player not running"}
        channels = self.store.list_channels()
        if not channels:
            self._send_ipc(["show-text", "TV Guide: No channels configured", 3000])
            return {"ok": True}

        # Show up to 10 channels centered around current channel
        cur_idx = 0
        if self.current_channel_id:
            for i, c in enumerate(channels):
                if c["id"] == self.current_channel_id:
                    cur_idx = i
                    break

        max_rows = 10
        if len(channels) <= max_rows:
            window = channels
        else:
            start = max(0, cur_idx - 4)
            end = start + max_rows
            if end > len(channels):
                end = len(channels)
                start = max(0, end - max_rows)
            window = channels[start:end]

        now_str = datetime.now().strftime("%I:%M %p").lstrip("0")
        lines = [f"═══ TV GUIDE ({now_str}) ═══"]
        for ch in window:
            marker = "▶ " if ch["id"] == self.current_channel_id else "   "
            ch_num = str(ch.get("number", 1)).zfill(2)
            live = self.store.get_live_state(ch, upcoming_count=1)
            if live["has_media"] and live["now_playing"]:
                ep = live["now_playing"]["title"]
                if len(ep) > 38:
                    ep = ep[:35] + "..."
                lines.append(f"{marker}CH {ch_num}  {ch['name']}  —  {ep}")
            else:
                lines.append(f"{marker}CH {ch_num}  {ch['name']}  —  (No Signal)")

        self._send_ipc(["show-text", "\n".join(lines), duration_ms])
        return {"ok": True}

    def _queue_next_item(self, state: Dict[str, Any]):
        next_item = state.get("next_item")
        if next_item and next_item.get("path"):
            self._send_ipc(["loadfile", next_item["path"], "append"])

    def tune(self, channel_id: str) -> Dict[str, Any]:
        channel = self.store.get_channel(channel_id)
        if not channel:
            return {"ok": False, "error": "Channel not found"}

        state = self.store.get_live_state(channel, upcoming_count=2)
        if not state["has_media"]:
            if self.is_running():
                ch_num = str(channel.get("number", 1)).zfill(2)
                self._send_ipc(["show-text", f"CH {ch_num} • {channel.get('name', 'TV')}\nNo Signal", 3000])
            return {"ok": False, "error": state.get("error", "No playable videos in channel")}

        if not self.is_running():
            if not self.start():
                return {"ok": False, "error": "Could not start mpv player"}

        now_playing = state["now_playing"]
        if self.current_channel_id and self.current_channel_id != channel["id"]:
            self.previous_channel_id = self.current_channel_id
            self.settings.update({"previous_channel_id": self.previous_channel_id})

        self.current_channel_id = channel["id"]
        self._current_file_path = now_playing["path"]
        self.settings.update({"last_channel_id": channel["id"]})

        # Set aspect ratio override
        aspect = channel.get("aspect", "auto")
        if aspect == "4:3":
            self._send_ipc(["set_property", "video-aspect-override", "4:3"])
        elif aspect == "16:9":
            self._send_ipc(["set_property", "video-aspect-override", "16:9"])
        else:
            self._send_ipc(["set_property", "video-aspect-override", "-1"])

        # Apply channel subtitle preference
        sub_pref = channel.get("subtitles", "auto")
        if sub_pref == "off":
            self._send_ipc(["set_property", "sid", "no"])
        elif sub_pref == "on":
            self._send_ipc(["set_property", "sid", "auto"])
            self._send_ipc(["set_property", "sub-visibility", True])
        else:
            self._send_ipc(["set_property", "sid", "auto"])

        # Load file directly at the exact live broadcast offset
        offset = max(0.0, float(now_playing["offset"]))
        resp = self._send_ipc(["loadfile", now_playing["path"], "replace", -1, f"start={offset:.2f}"])
        if not resp or resp.get("error") != "success":
            # Fallback for older mpv versions without index arg
            self._send_ipc(["loadfile", now_playing["path"], "replace", f"start={offset:.2f}"])

        # Pre-queue the next item for seamless back-to-back broadcast transitions
        self._queue_next_item(state)

        self.show_osd(channel, now_playing["title"])
        return {"ok": True, "channel": channel, "now_playing": now_playing}

    def step_channel(self, direction: int) -> Dict[str, Any]:
        """Channel up/down, automatically skipping channels with missing/unmounted media."""
        channels = self.store.list_channels()
        if not channels:
            return {"ok": False, "error": "No channels configured"}

        start_idx = 0
        if self.current_channel_id:
            for i, c in enumerate(channels):
                if c["id"] == self.current_channel_id:
                    start_idx = i
                    break

        step = 1 if direction >= 0 else -1
        for offset in range(1, len(channels) + 1):
            candidate = channels[(start_idx + offset * step) % len(channels)]
            state = self.store.get_live_state(candidate, upcoming_count=1)
            if state["has_media"]:
                return self.tune(candidate["id"])

        if self.is_running():
            self._send_ipc(["show-text", "No Signal — no playable channels found", 3500])
        return {"ok": False, "error": "No playable channels found. Check that your media drive is mounted."}

    def recall_channel(self) -> Dict[str, Any]:
        """Jump back to the previously watched channel (classic TV 'Last' button)."""
        prev_id = self.previous_channel_id or self.settings.get("previous_channel_id")
        if not prev_id or prev_id == self.current_channel_id:
            if self.is_running():
                self._send_ipc(["show-text", "No previous channel", 2000])
            return {"ok": False, "error": "No previous channel to recall"}
        if not self.store.get_channel(prev_id):
            return {"ok": False, "error": "Previous channel no longer exists"}
        return self.tune(prev_id)

    def cycle_subtitles(self) -> Dict[str, Any]:
        if not self.is_running():
            return {"ok": False, "error": "Player not running"}
        self._send_ipc(["cycle", "sub"])
        sid = self.get_property("sid")
        if sid is False or sid == "no" or sid is None:
            msg = "Subtitles: OFF"
        else:
            lang = self.get_property("current-tracks/sub/lang")
            title = self.get_property("current-tracks/sub/title")
            label = " • ".join(p for p in [lang, title] if p)
            msg = f"Subtitles: Track {sid}" + (f" ({label})" if label else "")
        self._send_ipc(["show-text", msg, 2500])
        return {"ok": True, "sid": sid, "label": msg}

    def cycle_audio(self) -> Dict[str, Any]:
        if not self.is_running():
            return {"ok": False, "error": "Player not running"}
        self._send_ipc(["cycle", "audio"])
        aid = self.get_property("aid")
        if aid is False or aid == "no" or aid is None:
            msg = "Audio: OFF"
        else:
            lang = self.get_property("current-tracks/audio/lang")
            title = self.get_property("current-tracks/audio/title")
            label = " • ".join(p for p in [lang, title] if p)
            msg = f"Audio: Track {aid}" + (f" ({label})" if label else "")
        self._send_ipc(["show-text", msg, 2500])
        return {"ok": True, "aid": aid, "label": msg}

    def get_sleep_timer_state(self) -> Dict[str, Any]:
        if self._sleep_after_episode:
            return {
                "active": True,
                "mode": "after_episode",
                "remaining_sec": None,
                "label": "After This Episode",
            }
        if self._sleep_deadline is not None:
            rem = max(0, int(round(self._sleep_deadline - time.time())))
            mins = (rem + 59) // 60
            return {
                "active": True,
                "mode": "minutes",
                "remaining_sec": rem,
                "label": f"{mins}m left" if mins > 0 else "<1m left",
            }
        return {
            "active": False,
            "mode": "off",
            "remaining_sec": None,
            "label": "Off",
        }

    def set_sleep_timer(self, minutes: int = 0, after_episode: bool = False) -> Dict[str, Any]:
        self._sleep_warned = False
        if after_episode:
            self._sleep_deadline = None
            self._sleep_after_episode = True
            msg = "Sleep Timer: After This Episode"
        elif minutes and minutes > 0:
            self._sleep_after_episode = False
            self._sleep_deadline = time.time() + (int(minutes) * 60)
            msg = f"Sleep Timer: {int(minutes)} min"
        else:
            self._sleep_deadline = None
            self._sleep_after_episode = False
            msg = "Sleep Timer: OFF"

        if self.is_running():
            self._send_ipc(["show-text", msg, 2500])
        return {"ok": True, "sleep_timer": self.get_sleep_timer_state()}

    def cycle_sleep_timer(self) -> Dict[str, Any]:
        state = self.get_sleep_timer_state()
        if not state["active"]:
            return self.set_sleep_timer(minutes=30)
        if state["mode"] == "minutes":
            rem_min = (state["remaining_sec"] or 0) / 60.0
            if rem_min <= 35:
                return self.set_sleep_timer(minutes=60)
            if rem_min <= 65:
                return self.set_sleep_timer(minutes=90)
            return self.set_sleep_timer(after_episode=True)
        return self.set_sleep_timer(minutes=0)

    def set_volume(self, action: str) -> Dict[str, Any]:
        if not self.is_running():
            return {"ok": False, "error": "Player not running"}
        if action == "up":
            if self.get_property("mute"):
                self._send_ipc(["set_property", "mute", False])
            self._send_ipc(["add", "volume", 5])
        elif action == "down":
            if self.get_property("mute"):
                self._send_ipc(["set_property", "mute", False])
            self._send_ipc(["add", "volume", -5])
        elif action == "mute":
            self._send_ipc(["cycle", "mute"])
        vol = self.get_property("volume")
        muted = self.get_property("mute")
        patch: Dict[str, Any] = {}
        if vol is not None:
            patch["volume"] = int(round(float(vol)))
            if action in ("up", "down"):
                self._send_ipc(["show-text", f"Volume: {patch['volume']}%", 2000])
        if muted is not None:
            patch["mute"] = bool(muted)
            if action == "mute":
                self._send_ipc(["show-text", "Muted" if patch["mute"] else f"Volume: {patch.get('volume', 100)}%", 2000])
        if patch:
            self.settings.update(patch)
        return {"ok": True, "volume": vol, "mute": muted}

    def toggle_fullscreen(self) -> Dict[str, Any]:
        if not self.is_running():
            return {"ok": False, "error": "Player not running"}
        self._send_ipc(["cycle", "fullscreen"])
        return {"ok": True, "fullscreen": self.get_property("fullscreen")}

    def get_startup_channel_id(self) -> Optional[str]:
        """Return the last-watched channel if it still exists, otherwise the first channel."""
        last_id = self.settings.get("last_channel_id")
        if last_id and self.store.get_channel(last_id):
            return last_id
        channels = self.store.list_channels()
        return channels[0]["id"] if channels else None

    def status(self) -> Dict[str, Any]:
        running = self.is_running()
        ch = self.store.get_channel(self.current_channel_id) if (running and self.current_channel_id) else None
        live = self.store.get_live_state(ch, upcoming_count=3) if ch else None
        return {
            "running": running,
            "channel_id": ch["id"] if ch else None,
            "channel_number": ch["number"] if ch else None,
            "channel_name": ch["name"] if ch else None,
            "previous_channel_id": self.previous_channel_id,
            "now_playing": live["now_playing"] if (live and live["has_media"]) else None,
            "volume": self.get_property("volume") if running else self.settings.get("volume", 100),
            "mute": self.get_property("mute") if running else self.settings.get("mute", False),
            "fullscreen": self.get_property("fullscreen") if running else False,
            "sleep_timer": self.get_sleep_timer_state(),
            "normalize_audio": bool(self.settings.get("normalize_audio", True)),
        }

    def _start_watcher(self):
        if self._watcher_thread and self._watcher_thread.is_alive():
            return
        self._stop_watcher.clear()
        self._watcher_thread = threading.Thread(target=self._watch_loop, daemon=True)
        self._watcher_thread.start()

    def _watch_loop(self):
        """Monitors seamless episode transitions, sleep timer, volume persistence, and idle fallback."""
        tick = 0
        while not self._stop_watcher.is_set():
            time.sleep(0.5)
            tick += 1
            if not self.is_running():
                continue

            # 1. Check timed Sleep Timer
            if self._sleep_deadline is not None:
                rem = self._sleep_deadline - time.time()
                if rem <= 60 and rem > 0 and not self._sleep_warned:
                    self._sleep_warned = True
                    self._send_ipc(["show-text", "Sleep Timer: TV turning off in 1 minute", 4000])
                elif rem <= 0:
                    self._send_ipc(["show-text", "Sleep Timer: Goodnight!", 2000])
                    time.sleep(1.0)
                    self.stop()
                    continue

            if not self.current_channel_id:
                continue

            # 2. Check if mpv seamlessly advanced to the pre-queued next episode
            live_path = self.get_property("path")
            if live_path and self._current_file_path and live_path != self._current_file_path:
                if self._sleep_after_episode:
                    self._send_ipc(["show-text", "Sleep Timer: Episode finished. Goodnight!", 2000])
                    time.sleep(1.0)
                    self.stop()
                    continue

                self._current_file_path = live_path
                ch = self.store.get_channel(self.current_channel_id)
                if ch:
                    state = self.store.get_live_state(ch, now=time.time() + 1.0, upcoming_count=2)
                    if state["has_media"]:
                        np = state["now_playing"]
                        self.show_osd(ch, np["title"], duration_ms=3500)
                        self._queue_next_item(state)

            # 3. Fallback if mpv ever becomes idle (e.g. single-file channel or bad file)
            idle = self.get_property("idle-active")
            if idle is True:
                if self._sleep_after_episode:
                    self.stop()
                    continue
                ch = self.store.get_channel(self.current_channel_id)
                if ch:
                    state = self.store.get_live_state(ch, now=time.time() + 0.5, upcoming_count=2)
                    if state["has_media"]:
                        np = state["now_playing"]
                        self._current_file_path = np["path"]
                        offset = max(0.0, float(np["offset"]))
                        resp = self._send_ipc(["loadfile", np["path"], "replace", -1, f"start={offset:.2f}"])
                        if not resp or resp.get("error") != "success":
                            self._send_ipc(["loadfile", np["path"], "replace", f"start={offset:.2f}"])
                        self._queue_next_item(state)
                        self.show_osd(ch, np["title"], duration_ms=3500)

            # 4. Every 10 seconds, persist any volume/mute changes made inside mpv
            if tick % 20 == 0:
                vol = self.get_property("volume")
                muted = self.get_property("mute")
                patch: Dict[str, Any] = {}
                if vol is not None:
                    patch["volume"] = int(round(float(vol)))
                if muted is not None:
                    patch["mute"] = bool(muted)
                if patch:
                    self.settings.update(patch)
