#!/usr/bin/env bash
set -euo pipefail

# ============================================================
# อ่านค่าจาก j.json ก่อน (ถ้ามี) — env var ที่ตั้งไว้แล้วจะมีลำดับสูงกว่า
# Priority: explicit env var > j.json > built-in default
# ============================================================
CONFIG_JSON="${CONFIG_JSON:-./j.json}"

if [ -f "$CONFIG_JSON" ]; then
  echo "[config] อ่านค่าจาก $CONFIG_JSON"
  _CONF=$(python3 - "$CONFIG_JSON" << 'PYEOF'
import json, sys
try:
    c = json.load(open(sys.argv[1]))
    MAP = {
        'threshold_rms':    'THRESHOLD_RMS',
        'threshold_factor': 'THRESHOLD_FACTOR',
        'chunk_duration':   'CHUNK_DURATION',
        'debounce_ms':      'DEBOUNCE_MS',
        'frame_ms':         'FRAME_MS',
        'samplerate':       'SAMPLERATE',
    }
    for jk, ek in MAP.items():
        if jk in c:
            print(f"{ek}={c[jk]}")
except Exception as e:
    import sys as _s; print(f"# err: {e}", file=_s.stderr)
PYEOF
  )
  # export เฉพาะ key ที่ยังไม่ได้ตั้งไว้ใน env
  while IFS='=' read -r _K _V; do
    [[ "$_K" =~ ^# ]] && continue
    [ -z "$_K" ] && continue
    # ถ้า env var ยังไม่ได้ตั้ง ให้ใช้ค่าจาก json
    if [ -z "${!_K+x}" ]; then
      export "${_K}=${_V}"
    fi
  done <<< "$_CONF"
fi

# ── Config defaults (ถ้าไม่มีจาก env หรือ json) ─────────────────────────────
SAMPLERATE=${SAMPLERATE:-16000}
CHUNK_DURATION=${CHUNK_DURATION:-0.5}
FRAME_MS=${FRAME_MS:-20}
THRESHOLD_RMS=${THRESHOLD_RMS:-0.0006}
THRESHOLD_FACTOR=${THRESHOLD_FACTOR:-3.5}
DEBOUNCE_MS=${DEBOUNCE_MS:-800}
BEEPFILE=${BEEPFILE:-beep.mp3}
WORKDIR="${HOME}/.termux_foot_detector"
DETECTOR_PY=${DETECTOR_PY:-"./detector.py"}
SLEEP_AFTER_FAIL=${SLEEP_AFTER_FAIL:-0.3}
SLEEP_BETWEEN_LOOPS=${SLEEP_BETWEEN_LOOPS:-0.1}

mkdir -p "$WORKDIR"
TMPWAV="${WORKDIR}/chunk.wav"

echo "========================================"
echo "  Footstep Detector — Night Outdoor"
echo "========================================"
echo "CONFIG    : ${CONFIG_JSON}"
echo "SAMPLERATE: ${SAMPLERATE} Hz | CHUNK: ${CHUNK_DURATION}s | FRAME: ${FRAME_MS}ms"
echo "RMS       : ${THRESHOLD_RMS} | FACTOR: ${THRESHOLD_FACTOR} | DEBOUNCE: ${DEBOUNCE_MS}ms"
echo "กด Ctrl+C เพื่อหยุด"
echo ""

# สร้าง beep ถ้าไม่มี
if [ ! -f "${BEEPFILE}" ]; then
  echo "[init] สร้างเสียงแจ้งเตือน -> ${BEEPFILE}"
  if command -v ffmpeg >/dev/null 2>&1; then
    ffmpeg -y -f lavfi -i "sine=frequency=1000:duration=0.15" \
      -af "afade=t=out:st=0.1:d=0.05" \
      -ar 22050 -ac 1 "${BEEPFILE}" >/dev/null 2>&1 \
      || echo "[warn] สร้าง beep ไม่สำเร็จ"
  fi
fi

if [ ! -f "$DETECTOR_PY" ]; then
  echo "[error] ไม่พบ detector.py ที่: $DETECTOR_PY"
  exit 1
fi

play_beep() {
  [ -f "$BEEPFILE" ] || return 0
  if command -v termux-media-player >/dev/null 2>&1; then
    termux-media-player play "$BEEPFILE" >/dev/null 2>&1 || true
  elif command -v mpv >/dev/null 2>&1; then
    mpv --no-terminal --really-quiet "$BEEPFILE" >/dev/null 2>&1 || true
  elif command -v ffplay >/dev/null 2>&1; then
    ffplay -nodisp -autoexit -loglevel quiet "$BEEPFILE" >/dev/null 2>&1 || true
  elif command -v aplay >/dev/null 2>&1; then
    aplay "$BEEPFILE" >/dev/null 2>&1 || true
  fi
}

cleanup() {
  rm -f "${TMPWAV}" || true
  echo ""
  echo "[exit] หยุด detector แล้ว"
  exit 0
}
trap cleanup INT TERM

record_chunk() {
  local out="$1" dur="$2" sr="$3"
  if command -v rec >/dev/null 2>&1; then
    rec -r "$sr" -c 1 -b 16 -e signed-integer "$out" \
      highpass 80 lowpass 3000 trim 0 "$dur" >/dev/null 2>&1
    return $?
  fi
  if command -v ffmpeg >/dev/null 2>&1; then
    ffmpeg -hide_banner -loglevel error \
      -f alsa -ac 1 -ar "$sr" -t "$dur" -i default \
      -af "highpass=f=80,lowpass=f=3000" -y "$out" >/dev/null 2>&1
    return $?
  fi
  local dur_int; dur_int=$(printf "%.0f" "$dur")
  arecord -d "$dur_int" -r "$sr" -f S16_LE -c 1 -t wav "$out" >/dev/null 2>&1
}

LAST_ALERT_TS=0
CYCLE=0

while true; do
  CYCLE=$((CYCLE + 1))
  if ! record_chunk "$TMPWAV" "$CHUNK_DURATION" "$SAMPLERATE"; then
    echo "[error] บันทึกเสียงล้มเหลว (รอบ ${CYCLE})"
    sleep "$SLEEP_AFTER_FAIL"
    continue
  fi
  if [ ! -s "$TMPWAV" ]; then
    sleep "$SLEEP_BETWEEN_LOOPS"
    continue
  fi

  set +e
  OUT=$(python3 -u "$DETECTOR_PY" "$TMPWAV" \
    --framems "$FRAME_MS" \
    --threshold "$THRESHOLD_RMS" \
    --thresholdfactor "$THRESHOLD_FACTOR" \
    --debouncems "$DEBOUNCE_MS" \
    --min-consecutive 2 2>/dev/null)
  set -e

  if [ -n "${OUT:-}" ]; then
    NOW_TS=$(date +%s%3N 2>/dev/null) || NOW_TS=$(($(date +%s) * 1000))
    ELAPSED=$(( NOW_TS - LAST_ALERT_TS ))
    if [ "$ELAPSED" -ge "$DEBOUNCE_MS" ]; then
      LAST_ALERT_TS=$NOW_TS
      TS_HUMAN=$(date '+%Y-%m-%d %H:%M:%S')
      echo ""
      echo "⚠️  ตรวจพบเสียงเดิน!  ${TS_HUMAN}"
      echo "    ${OUT}"
      echo ""
      play_beep
      if command -v termux-vibrate >/dev/null 2>&1; then
        termux-vibrate -d 400 -f >/dev/null 2>&1 || true
      fi
      if command -v termux-notification >/dev/null 2>&1; then
        termux-notification --title "🚨 Motion Detected" \
          --content "Footstep at ${TS_HUMAN}" --priority high >/dev/null 2>&1 || true
      fi
    fi
  fi

  rm -f "$TMPWAV" || true
  sleep "$SLEEP_BETWEEN_LOOPS"
done
