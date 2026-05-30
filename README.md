# Termux Footstep Detector (no-root, ARMv8)

## ไฟล์สำคัญ
- install_deps.sh   - ติดตั้ง pkg และ pip deps
- requirements.txt  - pip packages (jsonschema, Flask, paho-mqtt, python-dotenv)
- run_detector.sh   - loop: บันทึก -> แปลง -> detect -> beep
- detector.py       - pure-Python detector (wave, array, math)
- beep.mp3          - สร้างด้วย ffmpeg หากไม่มี

## ติดตั้ง (copy-paste)
```bash
chmod +x install_deps.sh run_detector.sh detector.py
./install_deps.sh
# (ถ้าต้องการ venv)
source .venv/bin/activate
pip install -r requirements.txt


วิธีรัน

bash run_detector.sh

วิธีรับเสียง หรือรับเสียงให้ ai วิเคราะ 15 วิ

rec -r 16000 -c 1 -b 16 -e signed-integer "$HOME/sneak_test.wav" trim 0 15.0


วิธีส่งให้ ai วิเคราะ คำสั่ง

sox "$HOME/sneak_test.wav" -n stat 2>&1


run_detector.sh
#!/usr/bin/env bash
# run_detector.sh  (production v5)
# Self-contained: PulseAudio auto-init -> mic self-test -> detect loop
#
# Usage:
#   PROFILE=indoor  bash run_detector.sh
#   PROFILE=outdoor bash run_detector.sh   (default)
#
# Profiles:
#   indoor  — phone inside house, sound through wall  (sensitive)
#   outdoor — phone near window/wall outside          (balanced)

set -euo pipefail

# ============================================================
# PROFILE PRESETS
# ============================================================
PROFILE=${PROFILE:-outdoor}

case "$PROFILE" in
  indoor)
    THRESHOLDRMS=${THRESHOLDRMS:-0.002}
    THRESHOLDFACTOR=${THRESHOLDFACTOR:-2.5}
    CHUNKDURATION=${CHUNKDURATION:-0.3}
    DEBOUNCEMS=${DEBOUNCEMS:-600}
    ;;
  outdoor)
    THRESHOLDRMS=${THRESHOLDRMS:-0.003}
    THRESHOLDFACTOR=${THRESHOLDFACTOR:-2.8}
    CHUNKDURATION=${CHUNKDURATION:-0.3}
    DEBOUNCEMS=${DEBOUNCEMS:-700}
    ;;
  *)
    echo "[ERROR] PROFILE ไม่ถูกต้อง: '$PROFILE'  ใช้ indoor หรือ outdoor"
    exit 1
    ;;
esac

SAMPLERATE=${SAMPLERATE:-16000}
FRAMEMS=${FRAMEMS:-30}
BEEPFILE=${BEEPFILE:-beep.mp3}
WORK_TMPDIR="${HOME}/.termux_foot_detector_tmp"
DETECTOR_PY=${DETECTOR_PY:-"./detector.py"}
SLEEP_AFTER_FAIL=${SLEEP_AFTER_FAIL:-0.2}
SLEEP_BETWEEN_LOOPS=${SLEEP_BETWEEN_LOOPS:-0.05}
# RMS ต่ำสุดที่ยืนยันว่า mic ส่งสัญญาณจริง (ถ้าต่ำกว่านี้ถือว่า silence)
MIC_LIVE_THRESHOLD=0.0001

# ============================================================
# PULSEAUDIO AUTO-INIT
# ============================================================
pulseaudio_init() {
  echo "[init] ตรวจสอบ PulseAudio..."

  # เริ่ม PulseAudio ถ้ายังไม่ทำงาน
  if ! pactl info >/dev/null 2>&1; then
    echo "[init] PulseAudio ไม่ทำงาน — เริ่มใหม่..."
    pulseaudio --start --daemonize=true >/dev/null 2>&1 || true
    sleep 1
  fi

  # โหลด module-sles-source ถ้ายังไม่มี
  if ! pactl list sources short 2>/dev/null | grep -q "OpenSL_ES_source"; then
    echo "[init] โหลด module-sles-source..."
    pactl load-module module-sles-source >/dev/null 2>&1 || {
      echo "[WARN] โหลด module-sles-source ล้มเหลว — จะใช้ default source แทน"
      return 0
    }
    sleep 0.5
  fi

  # ตั้ง default source เป็น microphone
  if pactl list sources short 2>/dev/null | grep -q "OpenSL_ES_source"; then
    pactl set-default-source OpenSL_ES_source >/dev/null 2>&1 || true
    echo "[init] Default source -> OpenSL_ES_source ✓"
  fi

  # บันทึกลง default.pa เพื่อให้ persistent ข้าม restart
  local PA_CONF="${PREFIX:-/data/data/com.termux/files/usr}/etc/pulse/default.pa"
  if [ -f "$PA_CONF" ] && ! grep -q "module-sles-source" "$PA_CONF" 2>/dev/null; then
    cat >> "$PA_CONF" << 'PAEOF'

### footstep-detector: load real mic source
load-module module-sles-source
set-default-source OpenSL_ES_source
PAEOF
    echo "[init] บันทึก module ลง default.pa (persistent) ✓"
  fi
}

# ============================================================
# MIC SELF-TEST
# ============================================================
mic_selftest() {
  echo "[selftest] ทดสอบไมโครโฟน (1 วินาที)..."
  local testfile="${WORK_TMPDIR}/selftest.wav"
  mkdir -p "$WORK_TMPDIR"

  rec -r "$SAMPLERATE" -c 1 -b 16 -e signed-integer \
    "$testfile" trim 0 1.0 >/dev/null 2>&1 || {
    echo "[ERROR] rec ล้มเหลว — ตรวจสอบ sox และ PulseAudio"
    exit 1
  }

  local rms
  rms=$(sox "$testfile" -n stat 2>&1 | awk '/RMS.*amplitude/ {print $3}')
  rm -f "$testfile"

  echo "[selftest] RMS = ${rms}"

  # เปรียบเทียบแบบ float โดยใช้ awk
  local is_live
  is_live=$(awk "BEGIN { print (${rms:-0} > ${MIC_LIVE_THRESHOLD}) ? \"1\" : \"0\" }")

  if [ "$is_live" = "0" ]; then
    echo "[ERROR] ไมโครโฟนส่งสัญญาณ silence (RMS=${rms})"
    echo "        รัน: pactl load-module module-sles-source"
    echo "        แล้ว: pactl set-default-source OpenSL_ES_source"
    exit 1
  fi

  echo "[selftest] ไมโครโฟนปกติ ✓"
}

# ============================================================
# STARTUP BANNER
# ============================================================
print_banner() {
  echo "════════════════════════════════════"
  echo " Footstep Detector — Production v5"
  echo "════════════════════════════════════"
  echo " PROFILE        : ${PROFILE}"
  echo " THRESHOLDRMS   : ${THRESHOLDRMS}"
  echo " THRESHOLDFACTOR: ${THRESHOLDFACTOR}"
  echo " CHUNKDURATION  : ${CHUNKDURATION}s"
  echo " DEBOUNCEMS     : ${DEBOUNCEMS}ms"
  echo "════════════════════════════════════"
  echo " กด Ctrl+C เพื่อหยุด"
}

# ============================================================
# HELPERS
# ============================================================
if [ ! -f "$DETECTOR_PY" ]; then
  echo "[ERROR] ไม่พบ: $DETECTOR_PY"
  exit 1
fi

# สร้าง beep ถ้าไม่มี
[ -f "${BEEPFILE}" ] || {
  command -v ffmpeg >/dev/null 2>&1 && \
    ffmpeg -y -f lavfi -i "sine=frequency=1500:duration=0.18" \
      -ar 22050 -ac 1 "${BEEPFILE}" >/dev/null 2>&1 || true
}

play_beep() {
  [ -f "$BEEPFILE" ] || return 0
  if command -v termux-media-player >/dev/null 2>&1; then
    termux-media-player play "$BEEPFILE" >/dev/null 2>&1 || true
  elif command -v mpv >/dev/null 2>&1; then
    mpv --no-terminal --really-quiet "$BEEPFILE" >/dev/null 2>&1 || true
  elif command -v ffplay >/dev/null 2>&1; then
    ffplay -nodisp -autoexit -loglevel quiet "$BEEPFILE" >/dev/null 2>&1 || true
  elif command -v aplay >/dev/null 2>&1 && command -v ffmpeg >/dev/null 2>&1; then
    ffmpeg -hide_banner -loglevel error -y -i "$BEEPFILE" -f wav - \
      | aplay >/dev/null 2>&1 || true
  fi
}

cleanup() {
  rm -f "${WORK_TMPDIR}/chunk.wav" || true
  rm -rf "$WORK_TMPDIR" || true
  echo ""
  echo "[stop] Cleanup done"
  exit 0
}
trap cleanup INT TERM

record_chunk() {
  local out="$1" dur="$2" sr="$3"
  if command -v rec >/dev/null 2>&1; then
    rec -r "$sr" -c 1 -b 16 -e signed-integer \
      "$out" trim 0 "$dur" >/dev/null 2>&1
    return $?
  fi
  if command -v ffmpeg >/dev/null 2>&1; then
    ffmpeg -hide_banner -loglevel error \
      -f alsa -ac 1 -ar "$sr" -t "$dur" -i default -y "$out" >/dev/null 2>&1
    return $?
  fi
  local dur_int; dur_int=$(printf "%.0f" "$dur")
  arecord -d "$dur_int" -r "$sr" -f S16_LE -c 1 -t wav "$out" >/dev/null 2>&1
}

# ============================================================
# MAIN
# ============================================================
mkdir -p "$WORK_TMPDIR"
TMPWAV="${WORK_TMPDIR}/chunk.wav"

pulseaudio_init
mic_selftest
print_banner

LAST_ALERT_TS=0
FAIL_COUNT=0
MAX_FAIL=5

while true; do
  if ! record_chunk "$TMPWAV" "$CHUNKDURATION" "$SAMPLERATE"; then
    FAIL_COUNT=$(( FAIL_COUNT + 1 ))
    echo "[WARN] บันทึกล้มเหลว (${FAIL_COUNT}/${MAX_FAIL})"
    if [ "$FAIL_COUNT" -ge "$MAX_FAIL" ]; then
      echo "[ERROR] ล้มเหลวต่อเนื่อง ${MAX_FAIL} ครั้ง — reinit PulseAudio..."
      pulseaudio_init
      FAIL_COUNT=0
    fi
    sleep "$SLEEP_AFTER_FAIL"
    continue
  fi
  FAIL_COUNT=0

  [ -s "$TMPWAV" ] || { sleep "$SLEEP_BETWEEN_LOOPS"; continue; }

  set +e
  OUT=$(python3 -u "$DETECTOR_PY" "$TMPWAV" \
    --framems "$FRAMEMS" \
    --threshold "$THRESHOLDRMS" \
    --thresholdfactor "$THRESHOLDFACTOR" \
    --debouncems "$DEBOUNCEMS" 2>/dev/null)
  set -e

  if [ -n "${OUT:-}" ]; then
    NOW_TS=$(date +%s%3N) || NOW_TS=$(($(date +%s)*1000))
    ELAPSED=$(( NOW_TS - LAST_ALERT_TS ))
    if [ "$ELAPSED" -ge "$DEBOUNCEMS" ]; then
      LAST_ALERT_TS=$NOW_TS
      echo "${OUT}"
      echo "⚠️  ตรวจพบเสียง [${PROFILE}]: $(date '+%Y-%m-%d %H:%M:%S')"
      play_beep
      command -v termux-vibrate >/dev/null 2>&1 && \
        termux-vibrate 200 >/dev/null 2>&1 || true
    fi
  fi

  rm -f "$TMPWAV" || true
  sleep "$SLEEP_BETWEEN_LOOPS"
done



python3 detector_ui.py

bash run_detector.sh

# ยืนยัน key ถูกบันทึก
cat ~/.detector_ui_settings.json | python3 -m json.tool | grep groq_key

# ทดสอบ Smart Analyze endpoint ตรง
curl -s -X POST http://localhost:6876/autoanalyze \
  -H "Content-Type: application/json" \
  -d '{"profile":"auto"}' | python3 -m json.tool# foot_detector1
