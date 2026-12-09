#!/usr/bin/env bash
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
pkill -f "$DIR/server.py" 2>/dev/null || true
pkill -f "retrotv_mpv.sock" 2>/dev/null || true
rm -f /tmp/retrotv_mpv.sock
echo "🛑 RetroTV stopped."
