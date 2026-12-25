#!/bin/bash
# Build the plain-language explainer for webshop owners (docs/assets/video/ashre-for-merchants.mp4).
#
#   1. scripts/video/build_story.py   runs the reference network (demo shop → operator → registry → agent) and
#                                     records the shop, products, prices and statuses the video shows into story.json
#   2. scripts/video/player.html      animates story.json; renderAt(t) is a pure function of time
#   3. scripts/video/record.mjs       renders frames through headless Chrome (1920×1080, 30 fps)
#   4. ffmpeg                         encodes H.264 MP4 + a poster frame (ffmpeg from PATH, else the static
#                                     binary bundled by the imageio-ffmpeg wheel, fetched by uv into its cache)
#
# Usage: scripts/video/build_video.sh            (needs Google Chrome, node ≥ 22, uv)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
VIDEO="$ROOT/scripts/video"
OUT="$ROOT/docs/assets/video"
WORK="${TMPDIR:-/tmp}/ashre-video.$$"
CHROME="${CHROME:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}"
PORT_HTTP=8777; PORT_CDP=9334
mkdir -p "$OUT" "$WORK"
trap 'kill $(jobs -p) 2>/dev/null || true; rm -rf "$WORK"' EXIT

(cd "$ROOT" && uv run python scripts/video/build_story.py)
python3 -m http.server "$PORT_HTTP" --bind 127.0.0.1 --directory "$VIDEO" >/dev/null 2>&1 &
"$CHROME" --headless=new --disable-gpu --hide-scrollbars --remote-debugging-port="$PORT_CDP" \
  --user-data-dir="$WORK/chrome" about:blank >/dev/null 2>&1 &
for _ in $(seq 1 50); do
  curl -sf "http://127.0.0.1:$PORT_CDP/json/version" >/dev/null && curl -sf "http://127.0.0.1:$PORT_HTTP/player.html" >/dev/null && break
  sleep 0.2
done
node "$VIDEO/record.mjs" "$PORT_CDP" "http://127.0.0.1:$PORT_HTTP/player.html?record=1" "$WORK/frames" frames 30

FFMPEG="$(command -v ffmpeg || true)"
if [ -z "$FFMPEG" ]; then
  FFMPEG="$(uv run --no-project --with imageio-ffmpeg python -c 'import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())' | tail -1)"
fi
"$FFMPEG" -y -loglevel error -framerate 30 -i "$WORK/frames/f_%05d.jpg" \
  -vf "scale=out_range=tv,format=yuv420p" -c:v libx264 -preset slow -crf 24 -movflags +faststart "$OUT/ashre-for-merchants.mp4"
"$FFMPEG" -y -loglevel error -i "$WORK/frames/f_00075.jpg" -vf scale=1280:-2 -q:v 3 "$OUT/ashre-for-merchants-poster.jpg"
ls -l "$OUT"
