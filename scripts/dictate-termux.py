#!/usr/bin/env python3
"""Termux microphone dictation for the OpenCode TUI plugin.

Records the Android device microphone with Termux:API's
``termux-microphone-record``, converts to 16 kHz mono WAV with ffmpeg, and
transcribes against the shared ``~/.config/opencode-hex-shim/config.json``
Whisper endpoint(s). If the configured endpoint is unreachable and a local
whisper-server binary/model is present, it starts a loopback server and retries.

State is written under ``$XDG_RUNTIME_DIR/dictate-<uid>/state.json`` so the TUI
plugin can detect the active Termux recording, matching the Linux script.
"""

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

HOME = os.path.expanduser("~")
UID = os.getuid()
RUNTIME = (
    os.environ.get("XDG_RUNTIME_DIR")
    or os.environ.get("TMPDIR")
    or os.path.join(os.environ.get("PREFIX", "/data/data/com.termux/files/usr"), "tmp")
)
STATE_DIR = os.path.join(RUNTIME, f"dictate-{UID}")
STATE = os.path.join(STATE_DIR, "state.json")
CONFIG = os.environ.get(
    "OPENCODE_HEX_SHIM_CONFIG",
    os.path.join(HOME, ".config", "opencode-hex-shim", "config.json"),
)


def load_config():
    try:
        with open(CONFIG) as f:
            return json.load(f)
    except Exception:
        return {}


def recorder():
    path = shutil.which("termux-microphone-record")
    if not path:
        sys.exit("dictate: termux-microphone-record not found (install Termux:API + pkg termux-api)")
    return path


def clear_state():
    try:
        os.unlink(STATE)
    except FileNotFoundError:
        pass


def start():
    rec = recorder()
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    if os.path.exists(STATE):
        subprocess.run([rec, "-q"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        clear_state()
    m4a = os.path.join(STATE_DIR, f"rec-{int(time.time())}.m4a")
    try:
        os.unlink(m4a)
    except OSError:
        pass
    p = subprocess.run(
        [rec, "-f", m4a, "-r", "16000", "-c", "1", "-e", "aac", "-b", "64", "-l", "300"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if p.returncode != 0:
        sys.exit(f"dictate: microphone start failed: {(p.stderr or p.stdout).strip()}")
    ok = False
    for _ in range(25):
        if os.path.exists(m4a) and os.path.getsize(m4a) > 0:
            ok = True
            break
        info = subprocess.run([rec, "-i"], capture_output=True, text=True).stdout
        if '"isRecording": true' in info:
            ok = True
            break
        time.sleep(0.1)
    if not ok:
        subprocess.run([rec, "-q"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        sys.exit("dictate: recorder did not start")
    with open(STATE, "w") as f:
        json.dump({"engine": "termux", "m4a": m4a, "started": time.time(), "pid": 0}, f)
    print(f"dictate: recording -> {m4a}", file=sys.stderr)


def stop_recorder(rec, m4a):
    subprocess.run([rec, "-q"], capture_output=True, text=True)
    for _ in range(30):
        info = subprocess.run([rec, "-i"], capture_output=True, text=True).stdout
        if '"isRecording": false' in info or "not recording" in info or not info.strip():
            break
        time.sleep(0.1)
    time.sleep(0.2)
    if not m4a or not os.path.exists(m4a) or os.path.getsize(m4a) < 512:
        return None
    return m4a


def endpoint_url(base):
    base = base.rstrip("/")
    if base.endswith("/inference") or base.endswith("/audio/transcriptions"):
        return base
    if base.endswith("/v1"):
        return base + "/audio/transcriptions"
    return base + "/v1/audio/transcriptions"


def multipart(fields, filename, filebytes):
    boundary = "----dictatetermux" + uuid.uuid4().hex
    out = bytearray()
    for key, value in fields.items():
        out += f"--{boundary}\r\n".encode()
        out += f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode()
        out += str(value).encode() + b"\r\n"
    out += f"--{boundary}\r\n".encode()
    out += f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode()
    out += b"Content-Type: audio/wav\r\n\r\n" + filebytes + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def transcribe_url(base, wav_path, cfg):
    with open(wav_path, "rb") as f:
        audio = f.read()
    fields = {
        "model": cfg.get("stt_model", "whisper-1"),
        "response_format": "json",
        "temperature": "0",
    }
    lang = cfg.get("language", "en")
    if lang and str(lang).lower() != "auto":
        fields["language"] = str(lang)
    body, ctype = multipart(fields, "audio.wav", audio)
    req = urllib.request.Request(
        endpoint_url(base),
        data=body,
        headers={"Content-Type": ctype, "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
        ctype_resp = resp.headers.get("Content-Type", "")
    if "json" in ctype_resp or raw[:1] in (b"{", b"["):
        data = json.loads(raw)
        if isinstance(data, dict) and "text" in data:
            return str(data.get("text", "")).strip()
    return raw.decode(errors="replace").strip()


def ensure_local_whisper():
    """Start a loopback whisper-server in Termux if binaries/models exist."""
    binary = os.path.join(HOME, ".local", "bin", "whisper-server")
    if not os.path.exists(binary):
        return False
    models_dir = os.path.join(HOME, ".local", "share", "whisper.cpp", "models")
    model = None
    for name in ("ggml-base.en-q5_1.bin", "ggml-base.en.bin"):
        path = os.path.join(models_dir, name)
        if os.path.exists(path):
            model = path
            break
    if not model:
        return False
    state_dir = os.path.join(HOME, ".local", "state", "whisper")
    os.makedirs(state_dir, exist_ok=True)
    log = open(os.path.join(state_dir, "server.log"), "a")
    proc = subprocess.Popen(
        [
            binary,
            "--host",
            "127.0.0.1",
            "--port",
            "8178",
            "--model",
            model,
            "--inference-path",
            "/v1/audio/transcriptions",
            "--convert",
            "--threads",
            "4",
            "-l",
            "en",
        ],
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        with open(os.path.join(state_dir, "server.pid"), "w") as f:
            f.write(f"{proc.pid}\n")
    except OSError:
        pass
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            with urllib.request.urlopen("http://127.0.0.1:8178/", timeout=1) as r:
                if r.status < 500:
                    return True
        except Exception:
            pass
        if proc.poll() is not None:
            return False
        time.sleep(0.25)
    return False


def transcribe(wav_path, cfg):
    urls = [str(u) for u in (cfg.get("stt_urls") or []) if str(u).strip()]
    if not urls:
        urls = ["http://127.0.0.1:8178"]
    errors = []
    for base in urls:
        try:
            return transcribe_url(base, wav_path, cfg)
        except urllib.error.HTTPError as e:
            errors.append(f"{base}: HTTP {e.code}")
        except Exception as e:
            errors.append(f"{base}: {e}")
    if ensure_local_whisper():
        try:
            return transcribe_url("http://127.0.0.1:8178", wav_path, cfg)
        except Exception as e:
            errors.append(f"local 8178: {e}")
    print("dictate: transcription failed: " + "; ".join(errors), file=sys.stderr)
    return None


def stop():
    try:
        with open(STATE) as f:
            state = json.load(f)
    except Exception:
        print("dictate: not recording", file=sys.stderr)
        return
    rec = recorder()
    m4a = state.get("m4a", "")
    final_m4a = stop_recorder(rec, m4a)
    clear_state()
    if not final_m4a:
        print("dictate: (empty recording)", file=sys.stderr)
        return
    wav = final_m4a[:-4] + ".wav" if final_m4a.endswith(".m4a") else final_m4a + ".wav"
    try:
        p = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", final_m4a, "-ar", "16000", "-ac", "1", wav],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if p.returncode != 0:
            print(f"dictate: ffmpeg failed: {p.stderr.strip()}", file=sys.stderr)
            return
        text = transcribe(wav, load_config())
    finally:
        for path in (final_m4a, wav):
            try:
                os.unlink(path)
            except OSError:
                pass
    if text is None:
        sys.exit(1)
    if not text:
        print("dictate: (empty transcript)", file=sys.stderr)
        return
    print(text, flush=True)


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ("start", "stop"):
        sys.exit("usage: dictate.py start|stop")
    if sys.argv[1] == "start":
        start()
    else:
        stop()


if __name__ == "__main__":
    main()
