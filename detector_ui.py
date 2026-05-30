#!/usr/bin/env python3
"""
detector_ui.py — Footstep Detector Web Control Panel (Smart Edition v8.2)
เปิดใช้งาน: python3 detector_ui.py [port]
ตัวอย่าง:   python3 detector_ui.py 6876

Fixes v8.2:
  [F1] {{ presets | safe }} — Jinja2 auto-escape ทำให้ JS parse error
       ทำให้ปุ่มทุกอันกดไม่ได้
  [F2] read_config_json() tolerant — รองรับ key ทั้ง threshold_rms และ thresholdrms
  [F3] write_config_json() เขียน j.json ด้วย key underscore เสมอ

Requires: flask  →  pip install flask --break-system-packages
Groq API: console.groq.com — ใส่ key ผ่าน UI
"""

import os, sys, json, queue, threading, subprocess, urllib.request, urllib.error
from datetime import datetime
from flask import Flask, Response, render_template_string, request, jsonify, stream_with_context

app = Flask(__name__)

# ── Global state ──────────────────────────────────────────────────────────────
detector_proc = None
proc_lock     = threading.Lock()
event_queue   = queue.Queue(maxsize=500)
event_history = []
history_lock  = threading.Lock()

BASE_DIR        = os.path.dirname(os.path.abspath(__file__))
DETECTOR_SCRIPT = os.path.join(BASE_DIR, 'run_detector.sh')
CONFIG_JSON     = os.path.join(BASE_DIR, 'j.json')
SETTINGS_FILE   = os.path.join(os.environ.get('HOME', '/tmp'), '.detector_ui_settings.json')

DEFAULT_SETTINGS = {
    'profile':          'outdoor',
    'samplerate':       '16000',
    'chunk_duration':   '0.5',
    'frame_ms':         '20',
    'threshold_rms':    '0.0010',
    'threshold_factor': '5.5',
    'debounce_ms':      '2200',
    'groq_key':         '',
}

PRESETS = {
    'indoor':  {
        'chunk_duration': '0.5', 'frame_ms': '20',
        'threshold_rms': '0.0008', 'threshold_factor': '4.5', 'debounce_ms': '1800',
    },
    'outdoor': {
        'chunk_duration': '0.5', 'frame_ms': '20',
        'threshold_rms': '0.0010', 'threshold_factor': '5.5', 'debounce_ms': '2200',
    },
}

GROQ_URL    = 'https://api.groq.com/openai/v1/chat/completions'
GROQ_MODEL  = 'llama-3.3-70b-versatile'
RECORD_SECS = 8

# [F2] key mapping — รองรับทั้ง underscore และ no-underscore format
KEY_ALIASES = {
    'threshold_rms':    ['threshold_rms',    'thresholdrms',    'THRESHOLD_RMS'],
    'threshold_factor': ['threshold_factor',  'thresholdfactor', 'THRESHOLD_FACTOR'],
    'chunk_duration':   ['chunk_duration',    'chunkduration',   'CHUNK_DURATION'],
    'frame_ms':         ['frame_ms',          'framems',         'FRAME_MS'],
    'debounce_ms':      ['debounce_ms',       'debouncems',      'DEBOUNCE_MS'],
    'samplerate':       ['samplerate',        'SAMPLERATE'],
    'profile':          ['profile'],
}

def _get_cfg(cfg: dict, canonical_key: str, default='?'):
    """อ่าน key จาก dict โดย fallback ทุก alias."""
    for alias in KEY_ALIASES.get(canonical_key, [canonical_key]):
        if alias in cfg:
            return str(cfg[alias])
    return default

# ── Config helpers ────────────────────────────────────────────────────────────
def load_settings():
    try:
        with open(SETTINGS_FILE) as f:
            return {**DEFAULT_SETTINGS, **json.load(f)}
    except Exception:
        return dict(DEFAULT_SETTINGS)

def save_settings(s):
    try:
        with open(SETTINGS_FILE, 'w') as f:
            json.dump(s, f, indent=2)
    except Exception:
        pass

def write_config_json(result: dict):
    """[F3] บันทึก j.json ด้วย underscore keys เสมอ."""
    cfg = {ck: _get_cfg(result, ck) for ck in KEY_ALIASES if _get_cfg(result, ck) != '?'}
    cfg['_updated'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with open(CONFIG_JSON, 'w') as f:
        json.dump(cfg, f, indent=2)
    return cfg

def read_config_json():
    """[F2] อ่าน j.json — tolerant ต่อทั้งสอง key format."""
    try:
        with open(CONFIG_JSON) as f:
            raw = json.load(f)
        merged = dict(DEFAULT_SETTINGS)
        for ck in KEY_ALIASES:
            v = _get_cfg(raw, ck)
            if v != '?':
                merged[ck] = v
        return merged
    except Exception:
        return None

# ── Event helpers ─────────────────────────────────────────────────────────────
def is_running():
    with proc_lock:
        return detector_proc is not None and detector_proc.poll() is None

def push_event(msg, etype='log'):
    ts    = datetime.now().strftime('%H:%M:%S')
    event = {'ts': ts, 'msg': msg, 'type': etype}
    with history_lock:
        event_history.append(event)
        if len(event_history) > 600:
            event_history.pop(0)
    try:
        event_queue.put_nowait(event)
    except queue.Full:
        pass

def _read_proc(proc):
    for raw in iter(proc.stdout.readline, b''):
        line = raw.decode('utf-8', errors='replace').rstrip()
        if not line:
            continue
        etype = 'alert' if ('⚠️' in line or 'ตรวจพบ' in line or 'Motion' in line) else 'log'
        push_event(line, etype)
    push_event('── detector หยุดทำงานแล้ว ──', 'system')

# ── Audio helpers ─────────────────────────────────────────────────────────────
def record_and_stat(seconds=RECORD_SECS):
    home    = os.environ.get('HOME', '/tmp')
    wavfile = os.path.join(home, '.detector_ui_ambient.wav')
    stats   = {}
    try:
        r1 = subprocess.run(
            ['rec', '-r', '16000', '-c', '1', '-b', '16', '-e', 'signed-integer',
             wavfile, 'highpass', '80', 'lowpass', '3000', 'trim', '0', str(seconds)],
            capture_output=True, timeout=seconds + 5,
        )
        if r1.returncode != 0 or not os.path.exists(wavfile):
            return None, 'rec ล้มเหลว'
        r2  = subprocess.run(['sox', wavfile, '-n', 'stat'],
                             capture_output=True, timeout=10, text=True)
        txt = r2.stderr + r2.stdout
        for line in txt.splitlines():
            if 'RMS' in line and 'amplitude' in line and 'delta' not in line:
                try: stats['rms'] = float(line.split()[-1])
                except: pass
            elif 'Maximum amplitude' in line:
                try: stats['max_amp'] = float(line.split()[-1])
                except: pass
            elif 'Rough' in line and 'frequency' in line:
                try: stats['freq'] = float(line.split()[-1])
                except: pass
            elif 'Mean    norm' in line:
                try: stats['mean_norm'] = float(line.split()[-1])
                except: pass
            elif 'RMS     delta' in line:
                try: stats['rms_delta'] = float(line.split()[-1])
                except: pass
        try: os.remove(wavfile)
        except OSError: pass
        return stats, None
    except Exception as e:
        return None, str(e)

# ── Heuristic tuner ───────────────────────────────────────────────────────────
def heuristic_tune(stats, profile_hint):
    rms       = stats.get('rms',       0.0005)
    max_amp   = stats.get('max_amp',   0.003)
    freq      = stats.get('freq',      1000)
    rms_delta = stats.get('rms_delta', 0.0002)

    detected    = ('outdoor' if profile_hint == 'auto' and (freq > 1500 or rms_delta > rms * 0.5)
                   else (profile_hint if profile_hint != 'auto' else 'outdoor'))
    thr         = round(max(rms * 3.5, max_amp * 0.60), 5)
    thr         = min(max(thr, 0.0005), 0.008)
    variability = rms_delta / max(rms, 1e-9)
    factor      = 6.0 if variability > 0.65 else (5.5 if variability > 0.40 else 4.5)
    debounce    = 2200 if detected == 'outdoor' else 1800

    return {
        'profile':          detected,
        'threshold_rms':    str(thr),
        'threshold_factor': str(round(factor, 1)),
        'chunk_duration':   '0.5',
        'frame_ms':         '20',
        'debounce_ms':      str(debounce),
        'samplerate':       '16000',
        'reasoning':        (f"env={detected} RMS={rms:.5f} MaxAmp={max_amp:.5f} "
                             f"Freq={freq:.0f}Hz var={variability:.2f} "
                             f"thr={thr} factor={factor}"),
        'method': 'heuristic',
    }

# ── Groq AI tuner ─────────────────────────────────────────────────────────────
def groq_tune(stats, profile_hint, api_key):
    prompt = (
        f"Audio signal processing for footstep detection on Android Termux.\n"
        f"Bandpass 80-3000Hz, chunk 0.5s, min-consecutive 2.\n"
        f"Trigger: chunk_rms > THRESHOLD_RMS AND chunk_rms > THRESHOLD_FACTOR * rolling_avg.\n\n"
        f"Ambient stats ({RECORD_SECS}s):\n"
        f"  RMS={stats.get('rms','N/A')}  MaxAmp={stats.get('max_amp','N/A')}\n"
        f"  Freq={stats.get('freq','N/A')}Hz  MeanNorm={stats.get('mean_norm','N/A')}\n"
        f"  RMS_delta={stats.get('rms_delta','N/A')}\n\n"
        f"Profile hint: {profile_hint} (auto/indoor/outdoor)\n"
        f"Context: outdoor=dry banana leaves+gravel+grass+twigs. "
        f"Sneaking chunk RMS: 0.003-0.015.\n"
        f"THRESHOLD_RMS: 0.0005-0.003. THRESHOLD_FACTOR: 4.0-7.0. DEBOUNCE_MS: 1500-2500.\n\n"
        f"Return ONLY valid JSON, no markdown:\n"
        f'{{"profile":"outdoor","threshold_rms":0.001,"threshold_factor":5.5,'
        f'"chunk_duration":0.5,"frame_ms":20,"debounce_ms":2200,"samplerate":16000,'
        f'"reasoning":"<1 sentence>"}}'
    )
    payload = json.dumps({
        'model': GROQ_MODEL, 'max_tokens': 300,
        'messages': [{'role': 'user', 'content': prompt}],
        'temperature': 0.1,
    }).encode()
    req = urllib.request.Request(
        GROQ_URL, data=payload,
        headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {api_key}'}
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read())
        text = data['choices'][0]['message']['content'].strip()
        if '```' in text:
            text = text.split('```')[1]
            if text.startswith('json'): text = text[4:]
        result = json.loads(text.strip())
        # normalize keys to underscore format
        result = {k.lower().replace(' ', '_'): v for k, v in result.items()}
        result['method'] = 'groq_ai'
        return result, None
    except urllib.error.HTTPError as e:
        return None, f'Groq HTTP {e.code}: {e.read().decode()[:200]}'
    except Exception as e:
        return None, str(e)

# ── Routes ────────────────────────────────────────────────────────────────────
@app.route('/')
def index():
    s = read_config_json() or load_settings()
    with history_lock:
        history = list(event_history[-60:])
    groq_key_set = bool(
        load_settings().get('groq_key') or os.environ.get('GROQ_API_KEY')
    )
    cfg_src = 'j.json' if os.path.exists(CONFIG_JSON) else '~/.detector_ui_settings.json'
    return render_template_string(
        HTML_TEMPLATE,
        s=s, running=is_running(), history=history,
        groq_key_set=groq_key_set,
        presets_json=json.dumps(PRESETS),   # ← ใช้ชื่อ presets_json แทน presets
        record_secs=RECORD_SECS,
        groq_model=GROQ_MODEL,
        cfg_src=cfg_src,
        config_json_path=CONFIG_JSON,
    )

@app.route('/start', methods=['POST'])
def start():
    global detector_proc
    if is_running():
        return jsonify({'ok': False, 'msg': 'กำลังทำงานอยู่แล้ว'})
    data = request.json or {}
    s    = read_config_json() or load_settings()
    for k in DEFAULT_SETTINGS:
        if k in data and k != 'groq_key':
            s[k] = str(data[k])

    env = os.environ.copy()
    env['SAMPLERATE']       = s.get('samplerate',       '16000')
    env['CHUNK_DURATION']   = s.get('chunk_duration',   '0.5')
    env['FRAME_MS']         = s.get('frame_ms',         '20')
    env['THRESHOLD_RMS']    = s.get('threshold_rms',    '0.0010')
    env['THRESHOLD_FACTOR'] = s.get('threshold_factor', '5.5')
    env['DEBOUNCE_MS']      = s.get('debounce_ms',      '2200')

    try:
        proc = subprocess.Popen(
            ['bash', DETECTOR_SCRIPT],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=env, cwd=BASE_DIR,
        )
        with proc_lock:
            detector_proc = proc
        threading.Thread(target=_read_proc, args=(proc,), daemon=True).start()
        push_event(
            f"▶ [{s.get('profile','?').upper()}] "
            f"RMS={env['THRESHOLD_RMS']} FACTOR={env['THRESHOLD_FACTOR']} "
            f"CHUNK={env['CHUNK_DURATION']}s DEBOUNCE={env['DEBOUNCE_MS']}ms",
            'system'
        )
        return jsonify({'ok': True, 'msg': 'เริ่มแล้ว'})
    except Exception as e:
        return jsonify({'ok': False, 'msg': str(e)})

@app.route('/stop', methods=['POST'])
def stop():
    global detector_proc
    with proc_lock:
        proc = detector_proc
    if proc is None or proc.poll() is not None:
        return jsonify({'ok': False, 'msg': 'ไม่มี process ที่ทำงานอยู่'})
    proc.terminate()
    try: proc.wait(timeout=3)
    except subprocess.TimeoutExpired: proc.kill()
    push_event('■ หยุด detector แล้ว', 'system')
    return jsonify({'ok': True, 'msg': 'หยุดแล้ว'})

@app.route('/status')
def status():
    with history_lock:
        alerts = sum(1 for e in event_history if e['type'] == 'alert')
    return jsonify({'running': is_running(), 'alerts': alerts,
                    'cfg_exists': os.path.exists(CONFIG_JSON)})

@app.route('/events')
def events():
    def generate():
        with history_lock:
            recent = list(event_history[-40:])
        for e in recent:
            yield f"data: {json.dumps(e, ensure_ascii=False)}\n\n"
        while True:
            try:
                e = event_queue.get(timeout=20)
                yield f"data: {json.dumps(e, ensure_ascii=False)}\n\n"
            except queue.Empty:
                yield f"data: {json.dumps({'ts':'','msg':'','type':'ping'})}\n\n"
    return Response(
        stream_with_context(generate()),
        mimetype='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )

@app.route('/autoanalyze', methods=['POST'])
def autoanalyze():
    data         = request.json or {}
    profile_hint = data.get('profile', 'auto')
    ui_s         = load_settings()
    api_key      = (data.get('groq_key', '').strip()
                    or os.environ.get('GROQ_API_KEY', '')
                    or ui_s.get('groq_key', ''))

    push_event(
        f"🎙 บันทึก {RECORD_SECS}s (bandpass 80-3000Hz) "
        f"[{profile_hint}] [{'Groq AI' if api_key else 'heuristic'}]...",
        'system'
    )
    stats, err = record_and_stat(RECORD_SECS)
    if stats is None:
        push_event(f'❌ {err}', 'alert')
        return jsonify({'ok': False, 'msg': err})

    push_event(
        f"📊 RMS={stats.get('rms',0):.5f} MaxAmp={stats.get('max_amp',0):.5f} "
        f"Freq={stats.get('freq',0):.0f}Hz δ={stats.get('rms_delta',0):.5f}",
        'system'
    )

    if api_key:
        push_event(f'🤖 Groq ({GROQ_MODEL})...', 'system')
        result, ai_err = groq_tune(stats, profile_hint, api_key)
        if result is None:
            push_event(f'⚠️ Groq error: {ai_err} → heuristic', 'alert')
            result = heuristic_tune(stats, profile_hint)
    else:
        result = heuristic_tune(stats, profile_hint)

    method = result.pop('method', 'heuristic')
    icon   = '🤖' if method == 'groq_ai' else '🔢'

    # [F3] บันทึก j.json ด้วย underscore keys
    try:
        write_config_json(result)
        push_event(f'💾 บันทึก j.json แล้ว → bash run_detector.sh จะใช้ค่านี้', 'system')
    except Exception as e:
        push_event(f'⚠️ บันทึก j.json ไม่สำเร็จ: {e}', 'alert')

    # บันทึก UI settings (เก็บ groq_key ด้วย)
    ui_s.update({k: str(result[k]) for k in
                 ['profile','threshold_rms','threshold_factor',
                  'chunk_duration','frame_ms','debounce_ms'] if k in result})
    save_settings(ui_s)

    push_event(
        f"{icon} [{method.upper()}] profile={result.get('profile','?')} "
        f"RMS={result.get('threshold_rms','?')} FACTOR={result.get('threshold_factor','?')} "
        f"CHUNK={result.get('chunk_duration','?')}s DEBOUNCE={result.get('debounce_ms','?')}ms",
        'system'
    )
    push_event(f"💡 {result.get('reasoning','')}", 'system')

    return jsonify({'ok': True, 'result': result, 'method': method, 'stats': stats})

@app.route('/configjson')
def configjson():
    try:
        with open(CONFIG_JSON) as f:
            return jsonify({'ok': True, 'data': json.load(f), 'path': CONFIG_JSON})
    except Exception as e:
        return jsonify({'ok': False, 'msg': str(e)})

@app.route('/mictest', methods=['POST'])
def mictest():
    push_event('🎤 ทดสอบ Mic 1 วินาที (bandpass 80-3000Hz)...', 'system')
    stats, err = record_and_stat(1)
    if stats is None:
        push_event(f'❌ {err}', 'alert')
        return jsonify({'ok': False, 'rms': None, 'msg': err})
    rms = stats.get('rms', 0)
    if rms < 0.0001:
        push_event(
            f'❌ Mic silence RMS={rms:.6f} '
            '→ pactl load-module module-sles-source && '
            'pactl set-default-source OpenSL_ES_source', 'alert'
        )
        return jsonify({'ok': False, 'rms': rms, 'msg': 'silence'})
    push_event(f'✅ Mic ปกติ RMS={rms:.6f}', 'system')
    return jsonify({'ok': True, 'rms': rms, 'msg': 'ok'})

@app.route('/clearlog', methods=['POST'])
def clearlog():
    with history_lock: event_history.clear()
    return jsonify({'ok': True})

@app.route('/savekey', methods=['POST'])
def savekey():
    data = request.json or {}
    s    = load_settings()
    s['groq_key'] = data.get('key', '').strip()
    save_settings(s)
    push_event('🔑 บันทึก Groq API key แล้ว', 'system')
    return jsonify({'ok': True})

# ── HTML Template ─────────────────────────────────────────────────────────────
HTML_TEMPLATE = r'''<!DOCTYPE html>
<html lang="th">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
<title>Footstep Detector</title>
<style>
:root{--bg:#0f1117;--card:#1a1d27;--border:#2a2d3a;--green:#00c896;
--red:#ff4757;--blue:#3b82f6;--yellow:#fbbf24;--orange:#fb923c;
--text:#e0e0e0;--muted:#6b7280}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);font-family:'Courier New',monospace;
font-size:13px;padding:12px;max-width:620px;margin:0 auto}
h1{font-size:18px;color:var(--green);margin-bottom:2px}
.sub{color:var(--muted);font-size:10px;margin-bottom:12px}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;
padding:14px;margin-bottom:11px}
.ct{font-size:9px;color:var(--muted);text-transform:uppercase;letter-spacing:1px;margin-bottom:11px}
.srow{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.dot{width:12px;height:12px;border-radius:50%;flex-shrink:0}
.dot.on{background:var(--green);box-shadow:0 0 7px var(--green);animation:p 1.4s infinite}
.dot.off{background:var(--muted)}
@keyframes p{0%,100%{opacity:1}50%{opacity:.25}}
.stxt{font-size:14px;font-weight:bold}
.stxt.on{color:var(--green)}.stxt.off{color:var(--muted)}
.badge{margin-left:auto;background:var(--red);color:#fff;border-radius:20px;
padding:2px 9px;font-size:11px;min-width:68px;text-align:center}
.cfgbadge{font-size:9px;color:var(--green);background:rgba(0,200,150,.1);
padding:2px 7px;border-radius:5px;margin-top:6px;width:100%}
.prow{display:flex;gap:7px;margin-bottom:12px}
.pbtn{flex:1;padding:10px 6px;border-radius:8px;border:2px solid var(--border);
background:transparent;color:var(--text);font-size:12px;cursor:pointer;
transition:all .18s;font-family:inherit}
.pbtn.ag{border-color:var(--green);color:var(--green);background:rgba(0,200,150,.07)}
.pbtn.ab{border-color:var(--blue);color:var(--blue);background:rgba(59,130,246,.07)}
.pg2{display:grid;grid-template-columns:1fr 1fr;gap:9px;margin-bottom:12px}
.pg3{display:grid;grid-template-columns:1fr 1fr 1fr;gap:9px;margin-bottom:12px}
.pf label{display:block;font-size:9px;color:var(--muted);margin-bottom:3px;
text-transform:uppercase;letter-spacing:.5px}
.pf input{width:100%;background:var(--bg);border:1px solid var(--border);
border-radius:6px;color:var(--text);padding:7px 9px;font-size:13px;font-family:inherit}
.pf input:focus{outline:none;border-color:var(--blue)}
.btn{width:100%;padding:13px;border-radius:10px;border:none;font-size:14px;
font-weight:bold;cursor:pointer;font-family:inherit;transition:all .15s}
.bs{background:var(--green);color:#000}
.bx{background:var(--red);color:#fff}
.bo{background:var(--orange);color:#000}
.btn:disabled{opacity:.35;cursor:not-allowed}
.brow{display:flex;gap:7px;margin-top:8px}
.bsm{padding:9px 10px;font-size:11px;background:rgba(255,255,255,.05);
color:var(--text);border-radius:7px;border:1px solid var(--border);
cursor:pointer;font-family:inherit;flex:1}
.rbar{height:4px;background:var(--border);border-radius:2px;margin-top:9px;overflow:hidden}
.rfill{height:100%;background:var(--green);border-radius:2px;width:0%;transition:width .5s}
.rv{font-size:10px;color:var(--muted);margin-top:4px;text-align:right}
#log{height:240px;overflow-y:auto;font-size:11px;line-height:1.85}
.ll{padding:1px 0;border-bottom:1px solid rgba(255,255,255,.03)}
.ll.alert{color:var(--red);font-weight:bold}
.ll.system{color:var(--blue)}
.ll .ts{color:var(--muted);font-size:9px;margin-right:5px}
.toast{position:fixed;top:12px;right:12px;left:12px;background:var(--card);
border:1px solid var(--border);border-radius:8px;padding:9px 14px;font-size:12px;
z-index:999;opacity:0;transition:opacity .3s;pointer-events:none;text-align:center}
.toast.show{opacity:1}
.krow{display:flex;gap:7px;margin-top:9px}
.krow input{flex:1;background:var(--bg);border:1px solid var(--border);
border-radius:6px;color:var(--text);padding:7px 9px;font-size:12px;font-family:inherit}
.mb{font-size:10px;color:var(--muted);text-align:center;margin-top:5px;min-height:14px}
.tag{display:inline-block;font-size:9px;padding:2px 6px;border-radius:8px;margin-left:4px}
.to{background:rgba(251,146,60,.15);color:var(--orange)}
.th{background:rgba(251,191,36,.15);color:var(--yellow)}
.chip{display:inline-block;font-size:9px;background:rgba(0,200,150,.1);
color:var(--green);padding:2px 6px;border-radius:5px;margin-left:4px}
</style>
</head>
<body>
<h1>⚡ Footstep Detector</h1>
<p class="sub">Smart v8.2 · Groq AI · j.json config sync · port {{ port }}</p>

<div class="card">
  <div class="ct">สถานะระบบ</div>
  <div class="srow">
    <div class="dot {{ 'on' if running else 'off' }}" id="dot"></div>
    <span class="stxt {{ 'on' if running else 'off' }}" id="stxt">
      {{ 'กำลังทำงาน' if running else 'หยุดทำงาน' }}
    </span>
    <span class="badge" id="abadge">0 alerts</span>
    <span class="cfgbadge" id="cfgbadge">📄 config: {{ cfg_src }}</span>
  </div>
</div>

<div class="card">
  <div class="ct">🤖 Smart Analyze
    <span class="tag {{ 'to' if groq_key_set else 'th' }}">
      {{ 'Groq AI' if groq_key_set else 'Heuristic' }}
    </span>
    <span class="chip">→ j.json</span>
  </div>
  <div class="prow">
    <button class="pbtn {{ 'ab' if s.profile == 'auto' else '' }}"
            id="bAuto" onclick="sp('auto')">🔍 Auto</button>
    <button class="pbtn {{ 'ag' if s.profile == 'indoor' else '' }}"
            id="bIn" onclick="sp('indoor')">🏠 Indoor</button>
    <button class="pbtn {{ 'ag' if s.profile == 'outdoor' else '' }}"
            id="bOut" onclick="sp('outdoor')">🌿 Outdoor</button>
  </div>
  <button class="btn bo" id="bAnalyze" onclick="doAnalyze()">
    🤖 วิเคราะห์สภาพแวดล้อม → บันทึก j.json ({{ record_secs }}s)
  </button>
  <div class="mb" id="mb"></div>
  <div class="krow">
    <input type="password" id="groqKey"
           placeholder="Groq API key (gsk_...) — ไม่ใส่ใช้ heuristic"
           value="{{ '' if not groq_key_set else '••••••••' }}">
    <button class="bsm" style="flex:0;padding:7px 12px" onclick="saveKey()">💾</button>
  </div>
</div>

<div class="card">
  <div class="ct">พารามิเตอร์ (อ่านจาก {{ cfg_src }})</div>
  <div class="pg2">
    <div class="pf">
      <label>THRESHOLD_RMS</label>
      <input id="threshold_rms" type="number" step="0.0001" min="0.0002"
             value="{{ s.threshold_rms }}">
    </div>
    <div class="pf">
      <label>THRESHOLD_FACTOR</label>
      <input id="threshold_factor" type="number" step="0.1" min="1.0"
             value="{{ s.threshold_factor }}">
    </div>
  </div>
  <div class="pg3">
    <div class="pf">
      <label>CHUNK_DURATION (s)</label>
      <input id="chunk_duration" type="number" step="0.1" min="0.3"
             value="{{ s.chunk_duration }}">
    </div>
    <div class="pf">
      <label>FRAME_MS</label>
      <input id="frame_ms" type="number" step="5" min="10"
             value="{{ s.frame_ms }}">
    </div>
    <div class="pf">
      <label>DEBOUNCE_MS</label>
      <input id="debounce_ms" type="number" step="100" min="500"
             value="{{ s.debounce_ms }}">
    </div>
  </div>
  <button class="btn {{ 'bx' if running else 'bs' }}" id="mainBtn" onclick="toggle()">
    {{ '■ หยุด Detector' if running else '▶ เริ่ม Detector' }}
  </button>
  <div class="brow">
    <button class="bsm" onclick="showCfg()">📄 ดู j.json</button>
    <button class="bsm" onclick="micTest()">🎤 Mic Test</button>
    <button class="bsm" onclick="clrLog()">🗑 ล้าง Log</button>
  </div>
  <div class="rbar"><div class="rfill" id="rBar"></div></div>
  <div class="rv" id="rv"></div>
</div>

<div class="card">
  <div class="ct">Event Log — real-time SSE</div>
  <div id="log">
    {% for e in history %}
    <div class="ll {{ e.type }}">
      <span class="ts">{{ e.ts }}</span>{{ e.msg }}
    </div>
    {% endfor %}
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
// [F1] FIX: ใช้ | safe เพื่อป้องกัน Jinja2 auto-escape ทำให้ JS ใช้ &quot; แทน "
const PRESETS  = {{ presets_json | safe }};
const REC_SECS = {{ record_secs }};
let profile = "{{ s.profile }}";
let running = {{ 'true' if running else 'false' }};
let alerts  = 0;
let es      = null;

function esc(s){
  return String(s)
    .replace(/&/g,'&amp;').replace(/</g,'&lt;')
    .replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}
function toast(msg, ms=2800){
  const t = document.getElementById('toast');
  t.textContent = msg; t.classList.add('show');
  setTimeout(() => t.classList.remove('show'), ms);
}

function sp(p){
  profile = p;
  ['bAuto','bIn','bOut'].forEach(id =>
    document.getElementById(id).classList.remove('ag','ab'));
  const map = {auto:'bAuto', indoor:'bIn', outdoor:'bOut'};
  const col = {auto:'ab', indoor:'ag', outdoor:'ag'};
  document.getElementById(map[p]).classList.add(col[p]);
  if(p !== 'auto' && PRESETS[p])
    Object.entries(PRESETS[p]).forEach(([k,v]) => {
      const el = document.getElementById(k); if(el) el.value = v;
    });
}

function getParams(){
  return {
    profile,
    threshold_rms:    document.getElementById('threshold_rms').value,
    threshold_factor: document.getElementById('threshold_factor').value,
    chunk_duration:   document.getElementById('chunk_duration').value,
    frame_ms:         document.getElementById('frame_ms').value,
    debounce_ms:      document.getElementById('debounce_ms').value,
  };
}

function applyResult(r){
  ['threshold_rms','threshold_factor','chunk_duration','frame_ms','debounce_ms']
    .forEach(k => { const el = document.getElementById(k); if(el && r[k]) el.value = r[k]; });
  if(r.profile && r.profile !== 'auto') sp(r.profile);
}

function updateUI(){
  document.getElementById('dot').className = 'dot ' + (running ? 'on' : 'off');
  const tx = document.getElementById('stxt');
  tx.className = 'stxt ' + (running ? 'on' : 'off');
  tx.textContent = running ? 'กำลังทำงาน' : 'หยุดทำงาน';
  const btn = document.getElementById('mainBtn');
  btn.className = 'btn ' + (running ? 'bx' : 'bs');
  btn.textContent = running ? '■ หยุด Detector' : '▶ เริ่ม Detector';
  btn.disabled = false;
}

async function toggle(){
  document.getElementById('mainBtn').disabled = true;
  if(running){
    const d = await fetch('/stop',{method:'POST'}).then(r=>r.json());
    toast(d.msg); running = false; updateUI();
    if(es){ es.close(); es = null; }
  } else {
    const d = await fetch('/start',{
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify(getParams())
    }).then(r=>r.json());
    toast(d.msg);
    if(d.ok){ running = true; updateUI(); connectSSE(); }
    else document.getElementById('mainBtn').disabled = false;
  }
}

async function doAnalyze(){
  const btn = document.getElementById('bAnalyze');
  btn.disabled = true;
  btn.textContent = `⏳ บันทึก ${REC_SECS}s — เงียบไว้...`;
  toast(`กรุณาเงียบ — บันทึก ${REC_SECS} วินาที...`, REC_SECS*1000+1500);
  const rawKey = document.getElementById('groqKey').value;
  const groqKey = rawKey.includes('•') ? '' : rawKey;
  try{
    const d = await fetch('/autoanalyze',{
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({profile, groq_key: groqKey})
    }).then(r=>r.json());
    if(d.ok){
      applyResult(d.result);
      const icon = d.method === 'groq_ai' ? '🤖 Groq' : '🔢 Heuristic';
      document.getElementById('mb').textContent =
        `${icon} → ${d.result.profile} | RMS=${d.result.threshold_rms} ` +
        `FACTOR=${d.result.threshold_factor} DEBOUNCE=${d.result.debounce_ms}ms ✅`;
      document.getElementById('cfgbadge').textContent = '📄 config: j.json (อัปเดตแล้ว ✅)';
      toast('✅ วิเคราะห์และบันทึก j.json สำเร็จ');
    } else { toast('❌ ' + d.msg); }
  } catch(e){ toast('❌ network error: ' + e.message); }
  btn.disabled = false;
  btn.textContent = `🤖 วิเคราะห์สภาพแวดล้อม → บันทึก j.json (${REC_SECS}s)`;
}

async function showCfg(){
  const d = await fetch('/configjson').then(r=>r.json());
  if(d.ok){
    alert('📄 j.json\n' + d.path + '\n\n' + JSON.stringify(d.data, null, 2));
  } else { toast('❌ ยังไม่มี j.json — กด Analyze ก่อน'); }
}

async function micTest(){
  toast('ทดสอบ Mic 1 วินาที...', 4000);
  const d = await fetch('/mictest',{method:'POST'}).then(r=>r.json());
  if(d.rms != null){
    const pct = Math.min(d.rms / 0.005 * 100, 100);
    document.getElementById('rBar').style.width  = pct + '%';
    document.getElementById('rBar').style.background = d.ok ? '#00c896' : '#ff4757';
    document.getElementById('rv').textContent =
      'RMS=' + d.rms.toFixed(6) + (d.ok ? ' ✅' : ' ❌ silence');
  }
  toast(d.ok ? '✅ Mic ปกติ' : '❌ Mic silence — ดู log');
}

async function saveKey(){
  const key = document.getElementById('groqKey').value;
  if(key.includes('•')){ toast('key ไม่เปลี่ยน'); return; }
  await fetch('/savekey',{
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({key})
  });
  toast('✅ บันทึก Groq key');
  if(key) document.getElementById('groqKey').value = '••••••••';
}

async function clrLog(){
  await fetch('/clearlog',{method:'POST'});
  document.getElementById('log').innerHTML = '';
  alerts = 0;
  document.getElementById('abadge').textContent = '0 alerts';
}

function appendLog(e){
  if(e.type === 'ping') return;
  const log = document.getElementById('log');
  const div = document.createElement('div');
  div.className = 'll ' + (e.type || '');
  div.innerHTML = (e.ts ? '<span class="ts">' + esc(e.ts) + '</span>' : '') + esc(e.msg);
  log.appendChild(div);
  log.scrollTop = log.scrollHeight;
  if(log.children.length > 400) log.removeChild(log.firstChild);
  if(e.type === 'alert'){
    alerts++;
    document.getElementById('abadge').textContent = alerts + ' alerts';
  }
}

function connectSSE(){
  if(es) es.close();
  es = new EventSource('/events');
  es.onmessage = ev => { try{ appendLog(JSON.parse(ev.data)); }catch(_){} };
  es.onerror   = ()  => setTimeout(connectSSE, 4000);
}

setInterval(async () => {
  const d = await fetch('/status').then(r=>r.json());
  if(d.running !== running){ running = d.running; updateUI(); }
  document.getElementById('abadge').textContent = d.alerts + ' alerts';
  if(d.cfg_exists)
    document.getElementById('cfgbadge').textContent = '📄 config: j.json ✅';
}, 5000);

if(running) connectSSE();
</script>
</body>
</html>'''

# ── Entry point ───────────────────────────────────────────────────────────────
if __name__ == '__main__':
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 5000
    app.jinja_env.globals.update(
        port=port, record_secs=RECORD_SECS, groq_model=GROQ_MODEL
    )

    cfg_info = ''
    if os.path.exists(CONFIG_JSON):
        try:
            with open(CONFIG_JSON) as f:
                raw = json.load(f)
            rms  = _get_cfg(raw, 'threshold_rms')
            fac  = _get_cfg(raw, 'threshold_factor')
            chu  = _get_cfg(raw, 'chunk_duration')
            cfg_info = f" RMS={rms} FACTOR={fac} CHUNK={chu}s"
        except Exception:
            cfg_info = ' (parse error)'

    push_event(f'🚀 Detector UI Smart v8.2 — port {port}', 'system')
    push_event(f'📄 j.json:{cfg_info if cfg_info else " ยังไม่มี — กด Analyze"}', 'system')

    print(f"╔══════════════════════════════════════════╗")
    print(f"║   Footstep Detector UI  Smart v8.2       ║")
    print(f"╠══════════════════════════════════════════╣")
    print(f"║  URL    : http://localhost:{port:<7}         ║")
    print(f"║  j.json :{cfg_info if cfg_info else ' ยังไม่มี → กด Analyze':<33} ║")
    print(f"║  Groq   : {'env GROQ_API_KEY' if os.environ.get('GROQ_API_KEY') else 'ใส่ผ่าน UI':<33} ║")
    print(f"╚══════════════════════════════════════════╝")
    app.run(host='0.0.0.0', port=port, debug=False, threaded=True)
