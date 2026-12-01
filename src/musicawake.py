#!/usr/bin/env python3
"""MusicAwake: connect to a Bluetooth speaker and play an MP3 at a scheduled time.

Usage:
    python3 musicawake.py [--speaker AA:BB:CC:DD:EE:FF] [--port 8080]
    python3 musicawake.py --play-now song.mp3 --device "Bedroom Speaker"   # test once

Speakers are named in devices/devices.json as {"Name": "MAC"}. --speaker is the
fallback used when an alarm has no device chosen.
Then open http://localhost:8080 to pick a song, speaker and time (24h, HH:MM).
Alarms repeat daily until deleted. Stdlib only; needs bluetoothctl plus one of
mpv / mpg123 / ffplay / cvlc for playback.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent
BASE = SRC_DIR.parent
MP3_DIR = BASE / "mp3"
ALARMS_FILE = BASE / "alarms.json"
INDEX_HTML = SRC_DIR / "index.html"
DEVICES_FILE = BASE / "devices" / "devices.json"

lock = threading.Lock()
SPEAKER = None


# ---------- Bluetooth ----------

def btctl(*args, timeout=20):
    try:
        r = subprocess.run(["bluetoothctl", *args], capture_output=True, text=True, timeout=timeout)
        return r.stdout + r.stderr
    except subprocess.TimeoutExpired:
        return ""


def is_connected(mac):
    return "Connected: yes" in btctl("info", mac)


def connect_speaker(mac, attempts=3):
    """Power on the adapter, pair/trust if needed, and connect. Returns True on success."""
    btctl("power", "on")
    for i in range(1, attempts + 1):
        if is_connected(mac):
            print(f"[bt] {mac} connected")
            return True
        info = btctl("info", mac)
        if "Paired: yes" not in info:
            print(f"[bt] {mac} not paired; scanning (put speaker in pairing mode)...")
            btctl("--timeout", "12", "scan", "on", timeout=20)
            print("[bt] pair:", btctl("pair", mac, timeout=30).strip().splitlines()[-1:] or "")
            btctl("trust", mac)
        print(f"[bt] connect attempt {i}/{attempts}")
        btctl("connect", mac, timeout=30)
        time.sleep(3)
    ok = is_connected(mac)
    print(f"[bt] {'connected' if ok else 'FAILED to connect to'} {mac}")
    return ok


def route_audio_to(mac):
    """Make the speaker the default PulseAudio/PipeWire sink, if pactl is available."""
    if not shutil.which("pactl"):
        return
    key = mac.replace(":", "_").lower()
    for _ in range(10):  # the sink can take a few seconds to appear
        out = subprocess.run(["pactl", "list", "short", "sinks"], capture_output=True, text=True).stdout
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) > 1 and key in parts[1].lower():
                subprocess.run(["pactl", "set-default-sink", parts[1]])
                print(f"[audio] default sink -> {parts[1]}")
                return
        time.sleep(1)
    print("[audio] speaker sink not found; playing on current default output")


# ---------- Playback ----------

PLAYERS = [
    ["mpv", "--no-video", "--really-quiet"],
    ["mpg123", "-q"],
    ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet"],
    ["cvlc", "--play-and-exit", "--quiet"],
]


def play(path):
    for cmd in PLAYERS:
        if shutil.which(cmd[0]):
            print(f"[play] {path.name} via {cmd[0]}")
            subprocess.run([*cmd, str(path)])
            return True
    print("[play] no MP3 player found: install one, e.g. `sudo apt install mpg123`")
    return False


def wake(song, device=None):
    path = (MP3_DIR / song).resolve()
    if path.parent != MP3_DIR.resolve() or not path.is_file():
        print(f"[wake] missing song: {song}")
        return
    mac = load_devices().get(device) if device else SPEAKER
    if device and not mac:
        print(f"[wake] device '{device}' not in {DEVICES_FILE.name}; using default")
        mac = SPEAKER
    if mac:
        mac = mac.upper()
        if connect_speaker(mac):
            route_audio_to(mac)
        else:
            print("[wake] playing anyway on default output")
    play(path)


# ---------- Storage ----------

def list_songs():
    if not MP3_DIR.is_dir():
        return []
    return sorted(p.name for p in MP3_DIR.iterdir() if p.is_file() and p.suffix.lower() == ".mp3")


def load_devices():
    """Return {name: MAC} from devices/devices.json."""
    try:
        return json.loads(DEVICES_FILE.read_text())
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as e:
        print(f"[warn] {DEVICES_FILE} is not valid JSON: {e}")
        return {}


def load_alarms():
    try:
        return json.loads(ALARMS_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def save_alarms(alarms):
    ALARMS_FILE.write_text(json.dumps(alarms, indent=2))


# ---------- Scheduler ----------

def scheduler():
    fired = set()  # (alarm id, date) pairs already played
    while True:
        now = datetime.now()
        hhmm, today = now.strftime("%H:%M"), now.date().isoformat()
        with lock:
            alarms = load_alarms()
        for a in alarms:
            key = (a["id"], today)
            if a["time"] == hhmm and key not in fired:
                fired.add(key)
                print(f"[alarm] {hhmm} -> {a['song']} on {a.get('device') or 'default'}")
                threading.Thread(target=wake, args=(a["song"], a.get("device")), daemon=True).start()
        time.sleep(5)


# ---------- Web ----------

TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class Handler(BaseHTTPRequestHandler):
    def send_json(self, data, code=200):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            body = INDEX_HTML.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/songs":
            self.send_json(list_songs())
        elif self.path == "/api/devices":
            self.send_json(sorted(load_devices()))
        elif self.path == "/api/alarms":
            with lock:
                self.send_json(load_alarms())
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        if self.path != "/api/alarms":
            return self.send_json({"error": "not found"}, 404)
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        except (ValueError, json.JSONDecodeError):
            return self.send_json({"error": "bad json"}, 400)
        song, t, device = data.get("song"), data.get("time", ""), data.get("device") or None
        if song not in list_songs():
            return self.send_json({"error": "unknown song"}, 400)
        if not TIME_RE.match(t):
            return self.send_json({"error": "time must be HH:MM (24h)"}, 400)
        if device and device not in load_devices():
            return self.send_json({"error": "unknown device"}, 400)
        with lock:
            alarms = load_alarms()
            alarm = {"id": uuid.uuid4().hex[:8], "song": song, "time": t, "device": device}
            alarms.append(alarm)
            save_alarms(alarms)
        self.send_json(alarm, 201)

    def do_DELETE(self):
        m = re.fullmatch(r"/api/alarms/(\w+)", self.path)
        if not m:
            return self.send_json({"error": "not found"}, 404)
        with lock:
            save_alarms([a for a in load_alarms() if a["id"] != m.group(1)])
        self.send_json({"ok": True})

    def log_message(self, *args):
        pass


def main():
    global SPEAKER
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--speaker", default=os.environ.get("SPEAKER_MAC"),
                    help="Bluetooth MAC of the speaker (or set SPEAKER_MAC)")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--play-now", metavar="SONG", help="connect and play SONG from MP3/ immediately, then exit")
    ap.add_argument("--device", help="with --play-now: device name from devices/devices.json")
    args = ap.parse_args()
    SPEAKER = args.speaker.upper() if args.speaker else None
    MP3_DIR.mkdir(exist_ok=True)

    if args.play_now:
        wake(args.play_now, args.device)
        return

    threading.Thread(target=scheduler, daemon=True).start()
    print(f"MusicAwake on http://localhost:{args.port}  (songs from {MP3_DIR})")
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
