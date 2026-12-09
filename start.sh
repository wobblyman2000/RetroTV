#!/usr/bin/env bash
set -e
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if pgrep -f "$DIR/server.py" >/dev/null 2>&1; then
  echo "📺 RetroTV is already running at http://localhost:4250"
else
  nohup python3 "$DIR/server.py" > "$DIR/retrotv.log" 2>&1 &
  sleep 1
  echo "📺 RetroTV started at http://localhost:4250"
fi

if command -v xdg-open >/dev/null 2>&1; then
  xdg-open "http://localhost:4250" >/dev/null 2>&1 &
fi
