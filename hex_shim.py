#!/usr/bin/env python3
"""Minimal Hex-compatible local dictation API for the OpenCode desktop app.

The OpenCode desktop client's dictation feature talks to Hex over localhost HTTP,
discovering the port/token from ``$HEX_APPLICATION_SUPPORT_DIR/local-api.json``.
This daemon implements the capture endpoints it uses, records the local
microphone with pw-record/arecord, and transcribes either through a LAN
Whisper server or a local Vosk model.

Endpoints:
  GET  /capabilities
  GET  /models
  POST /dictations
  POST /dictations/<id>/heartbeat
  GET  /dictations/<id>/partials
  POST /dictations/<id>/finish
  POST /dictations/<id>/cancel
  POST /transcriptions?model=...
"""

import fcntl
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HOME = os.path.expanduser("~")
SUPPORT_DIR = os.environ.get("HEX_APPLICATION_SUPPORT_DIR") or os.path.join(
    HOME, ".local", "share", "hex"
)
ENDPOINT_FILE = os.path.join(SUPPORT_DIR, "local-api.json")
STATE_DIR = os.path.join(
    os.environ.get("XDG_STATE_HOME") or os.path.join(HOME, ".local", "state"),
    "opencode-hex-shim",
)
RUNTIME_DIR = os.path.join(
    os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/opencode-hex-shim-{os.getuid()}",
    "opencode-hex-shim",
)
CONFIG_FILE = os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"),
    "opencode-hex-shim",
    "config.json",
)

DEFAULT_CONFIG = {
    # Tried in order before falling back to the local Vosk model.
    "stt_urls": [],
    "stt_model": "whisper-1",
    "language": "en",
    "local_vosk_model": os.path.join(
        HOME, ".local", "share", "vosk-models", "vosk-model-small-en-us-0.15"
    ),
    "preload_vosk": True,
    "heartbeat_timeout": 10.0,
    "min_duration": 0.25,
}

CONFIG = dict(DEFAULT_CONFIG)
if os.path.exists(CONFIG_FILE):
    try:
        with open(CONFIG_FILE) as f:
            CONFIG.update(json.load(f))
    except Exception as exc:
        print(f"hex-shim: bad config {CONFIG_FILE}: {exc}", file=sys.stderr, flush=True)

# Environment overrides are handy for tests/one-off runs.
if os.environ.get("HEX_SHIM_STT_URLS"):
    CONFIG["stt_urls"] = [
        u.strip() for u in os.environ["HEX_SHIM_STT_URLS"].split(",") if u.strip()
    ]
if os.environ.get("HEX_SHIM_LOCAL_VOSK_MODEL"):
    CONFIG["local_vosk_model"] = os.path.expanduser(
        os.environ["HEX_SHIM_LOCAL_VOSK_MODEL"]
    )

LOG_LOCK = threading.Lock()


def log(msg):
    with LOG_LOCK:
        print(f"hex-shim: {time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Local Vosk (lazy or preloaded)


VOSK_LOCK = threading.Lock()
VOSK_MODEL = None
VOSK_LOAD_ERROR = None


def load_vosk():
    global VOSK_MODEL, VOSK_LOAD_ERROR
    if VOSK_MODEL is not None or VOSK_LOAD_ERROR is not None:
        return VOSK_MODEL
    with VOSK_LOCK:
        if VOSK_MODEL is not None or VOSK_LOAD_ERROR is not None:
            return VOSK_MODEL
        try:
            from vosk import Model, SetLogLevel

            SetLogLevel(-1)
            t0 = time.time()
            VOSK_MODEL = Model(os.path.expanduser(CONFIG["local_vosk_model"]))
            log(f"loaded local Vosk model in {time.time() - t0:.2f}s")
        except Exception as exc:
            VOSK_LOAD_ERROR = str(exc)
            log(f"local Vosk unavailable: {exc}")
        return VOSK_MODEL


def preload_vosk():
    if CONFIG.get("preload_vosk"):
        load_vosk()


def transcribe_vosk(wav_path):
    model = load_vosk()
    if model is None:
        raise RuntimeError(f"local Vosk unavailable: {VOSK_LOAD_ERROR}")
    from vosk import KaldiRecognizer

    with VOSK_LOCK:
        with wave.open(wav_path, "rb") as w:
            rec = KaldiRecognizer(model, w.getframerate())
            parts = []
            while True:
                data = w.readframes(4000)
                if not data:
                    break
                if rec.AcceptWaveform(data):
                    parts.append(json.loads(rec.Result()).get("text", ""))
            parts.append(json.loads(rec.FinalResult()).get("text", ""))
    return " ".join(p for p in parts if p).strip()


# ---------------------------------------------------------------------------
# LAN Whisper server


def endpoint_url(base):
    base = base.rstrip("/")
    if base.endswith("/inference") or base.endswith("/audio/transcriptions"):
        return base
    if base.endswith("/v1"):
        return base + "/audio/transcriptions"
    return base + "/v1/audio/transcriptions"


def multipart(fields, filename, filebytes):
    boundary = "----hexshim" + uuid.uuid4().hex
    out = bytearray()
    for key, value in fields.items():
        out += f"--{boundary}\r\n".encode()
        out += f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode()
        out += str(value).encode() + b"\r\n"
    out += f"--{boundary}\r\n".encode()
    out += (
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode()
    )
    out += b"Content-Type: audio/wav\r\n\r\n" + filebytes + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def json_from_response(raw, ctype):
    if "json" in ctype or raw[:1] in (b"{", b"["):
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    return {}


def transcribe_remote(wav_path):
    with open(wav_path, "rb") as f:
        audio = f.read()
    fields = {
        "model": CONFIG.get("stt_model", "whisper-1"),
        "response_format": "json",
        "temperature": "0",
    }
    lang = CONFIG.get("language", "en")
    if lang and str(lang).lower() != "auto":
        fields["language"] = lang
    body, ctype = multipart(fields, "audio.wav", audio)
    errors = []
    try:
        with wave.open(wav_path, "rb") as w:
            duration = w.getnframes() / float(w.getframerate() or 16000)
    except Exception:
        duration = 10.0
    # Keep total time comfortably under the desktop app's 30 s finish limit.
    timeout = min(18.0, max(5.0, 2.5 + duration * 0.55))
    for base in CONFIG.get("stt_urls") or []:
        url = endpoint_url(base)
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": ctype, "Accept": "application/json"},
            method="POST",
        )
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                ctype_resp = resp.headers.get("Content-Type", "")
            data = json_from_response(raw, ctype_resp)
            if "text" in data:
                text = str(data.get("text", "")).strip()
                log(f"remote STT ok via {url} in {time.time() - t0:.2f}s")
                return text
            if "json" not in ctype_resp.lower():
                # whisper.cpp without json support could return plain text
                log(f"remote STT ok via {url} in {time.time() - t0:.2f}s")
                return raw.decode(errors="replace").strip()
            errors.append(f"{url}: response missing text field")
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:160].decode(errors="replace")
            errors.append(f"{url}: HTTP {exc.code} {detail}")
        except Exception as exc:
            errors.append(f"{url}: {exc}")
        log(f"remote STT failed via {url}: {errors[-1]}")
    if errors:
        log("all remote STT failed: " + "; ".join(errors))
    return None


def transcribe_file(wav_path):
    text = transcribe_remote(wav_path)
    if text is not None:
        return text
    t0 = time.time()
    text = transcribe_vosk(wav_path)
    log(f"local Vosk STT in {time.time() - t0:.2f}s")
    return text


# ---------------------------------------------------------------------------
# Recorder and capture state


def recorder_cmd(path):
    if shutil.which("pw-record"):
        return [
            "pw-record",
            "--rate",
            "16000",
            "--channels",
            "1",
            "--format",
            "s16",
            path,
        ]
    if shutil.which("arecord"):
        return ["arecord", "-q", "-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "wav", path]
    raise RuntimeError("neither pw-record nor arecord found")


class Capture:
    def __init__(self, cap_id, owner, source, wav, proc):
        self.id = cap_id
        self.owner = owner
        self.source = source
        self.wav = wav
        self.proc = proc
        self.started = time.monotonic()
        self.last_heartbeat = self.started
        self.state = "recording"  # or "finishing"


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.next_id = 1
        self.active = None  # single active capture (Hex also records one at a time)


STATE = State()
STOP = threading.Event()


def start_recorder(wav_path):
    proc = subprocess.Popen(
        recorder_cmd(wav_path),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=False,
    )
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("recorder exited immediately")
        try:
            if os.path.exists(wav_path) and os.path.getsize(wav_path) > 44:
                return proc
        except OSError:
            pass
        time.sleep(0.05)
    # Some recorders only write the header on the first audio block; keep going if alive.
    if proc.poll() is not None:
        raise RuntimeError("recorder exited immediately")
    return proc


def stop_recorder(proc, wav_path):
    if proc is not None and proc.poll() is None:
        try:
            proc.send_signal(signal.SIGINT)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
    try:
        if os.path.exists(wav_path) and os.path.getsize(wav_path) > 44:
            # Ensure the WAV header matches the bytes on disk even if killed.
            size = os.path.getsize(wav_path)
            data_bytes = (size - 44) // 2 * 2
            with open(wav_path, "r+b") as f:
                f.seek(4)
                f.write((36 + data_bytes).to_bytes(4, "little"))
                f.seek(40)
                f.write(data_bytes.to_bytes(4, "little"))
                f.truncate(44 + data_bytes)
    except Exception:
        pass


def discard_capture(cap, reason):
    if cap is None:
        return
    stop_recorder(cap.proc, cap.wav)
    try:
        os.unlink(cap.wav)
    except OSError:
        pass
    log(f"capture {cap.id} discarded ({reason})")


def expire_heartbeats():
    timeout = float(CONFIG.get("heartbeat_timeout", 10.0))
    while not STOP.wait(0.5):
        stale = None
        with STATE.lock:
            cap = STATE.active
            if (
                cap is not None
                and cap.state == "recording"
                and time.monotonic() - cap.last_heartbeat > timeout
            ):
                STATE.active = None
                stale = cap
        if stale is not None:
            discard_capture(stale, "heartbeat timeout")


def wav_duration(path):
    try:
        with wave.open(path, "rb") as w:
            rate = w.getframerate() or 16000
            return w.getnframes() / float(rate)
    except Exception:
        return 0.0


# ---------------------------------------------------------------------------
# HTTP handler


TOKEN = secrets.token_urlsafe(32)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "hex-shim/1.0"

    def log_message(self, fmt, *args):
        # Keep per-request noise out of the journal; lifecycle events are logged explicitly.
        pass

    # helpers
    def send_json(self, status, obj):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_empty(self, status):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def read_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def authorized(self):
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self.send_json(401, {"code": "unauthorized"})
            return False
        return True

    def owner_ok(self, cap):
        return cap is not None and self.headers.get("x-hex-dictation-token") == cap.owner

    def find_capture(self, cap_id, require_owner=True):
        with STATE.lock:
            cap = STATE.active
        if cap is None or cap.id != cap_id:
            return None
        if require_owner and not self.owner_ok(cap):
            return None
        return cap

    def capture_path(self):
        parsed = urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 3 and parts[0] == "dictations" and parts[1].isdigit():
            return int(parts[1]), parts[2], parsed
        if len(parts) == 2 and parts[0] == "dictations" and parts[1].isdigit():
            return int(parts[1]), "", parsed
        return None, None, parsed

    # GET
    def do_GET(self):
        if not self.authorized():
            return
        path = urlparse(self.path).path
        if path == "/capabilities":
            self.send_json(
                200,
                {
                    "serviceCapture": True,
                    "dictationPartials": False,
                    "version": "hex-shim-1.0",
                },
            )
            return
        if path == "/models":
            self.send_json(
                200,
                [
                    {"id": "whisper-remote", "installed": True, "verified": True},
                    {"id": "local-vosk", "installed": True, "verified": True},
                ],
            )
            return
        cap_id, action, _ = self.capture_path()
        if cap_id is not None and action == "partials":
            cap = self.find_capture(cap_id)
            if cap is None:
                self.send_json(404, {"code": "dictation-not-active"})
                return
            # Partial streaming is optional; an empty SSE response makes the client
            # use the final transcript from /finish.
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_json(404, {"code": "not_found"})

    # POST
    def do_POST(self):
        if not self.authorized():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        body = self.read_body()

        if path == "/dictations":
            self.start_capture(body)
            return

        if path == "/transcriptions":
            self.transcribe_upload(body)
            return

        cap_id, action, _ = self.capture_path()
        if cap_id is None:
            self.send_json(404, {"code": "not_found"})
            return
        cap = self.find_capture(cap_id)
        if cap is None:
            self.send_json(404, {"code": "dictation-not-active"})
            return
        if action == "heartbeat":
            cap.last_heartbeat = time.monotonic()
            self.send_empty(204)
            return
        if action == "cancel":
            with STATE.lock:
                if STATE.active is cap:
                    STATE.active = None
            discard_capture(cap, "cancelled by client")
            self.send_empty(204)
            return
        if action == "finish":
            self.finish_capture(cap)
            return
        self.send_json(404, {"code": "not_found"})

    def start_capture(self, body):
        try:
            payload = json.loads(body or b"{}")
        except Exception:
            payload = {}
        source = payload.get("source") or "OpenCode"
        with STATE.lock:
            if STATE.active is not None:
                self.send_json(409, {"code": "dictation-busy"})
                return
            cap_id = STATE.next_id
            STATE.next_id += 1
            owner = secrets.token_hex(16)
            wav = os.path.join(RUNTIME_DIR, f"rec-{cap_id}-{int(time.time())}.wav")
            try:
                proc = start_recorder(wav)
            except Exception as exc:
                log(f"capture {cap_id} failed to start recorder: {exc}")
                self.send_json(503, {"code": "service-capture-unavailable"})
                return
            cap = Capture(cap_id, owner, source, wav, proc)
            STATE.active = cap
        log(f"capture {cap_id} started (source={source})")
        self.send_json(200, {"id": cap_id, "ownerToken": owner})

    def finish_capture(self, cap):
        with STATE.lock:
            if STATE.active is cap:
                STATE.active = None
            cap.state = "finishing"
        stop_recorder(cap.proc, cap.wav)
        duration = wav_duration(cap.wav)
        min_dur = float(CONFIG.get("min_duration", 0.25))
        if duration < min_dur:
            log(f"capture {cap.id} too short ({duration:.2f}s)")
            try:
                os.unlink(cap.wav)
            except OSError:
                pass
            self.send_json(200, {"transcript": ""})
            return
        t0 = time.time()
        try:
            text = transcribe_file(cap.wav)
        except Exception as exc:
            log(f"capture {cap.id} transcription failed: {exc}")
            try:
                os.unlink(cap.wav)
            except OSError:
                pass
            self.send_json(500, {"code": "transcription-failed"})
            return
        try:
            os.unlink(cap.wav)
        except OSError:
            pass
        log(
            f"capture {cap.id} finished duration={duration:.2f}s total={time.time() - t0:.2f}s chars={len(text or '')}"
        )
        self.send_json(200, {"transcript": text or ""})

    def transcribe_upload(self, body):
        fd, path = tempfile.mkstemp(prefix="upload-", suffix=".wav", dir=RUNTIME_DIR)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(body)
            if wav_duration(path) < float(CONFIG.get("min_duration", 0.25)):
                self.send_json(200, {"transcript": ""})
                return
            text = transcribe_file(path)
            self.send_json(200, {"transcript": text or ""})
        except Exception as exc:
            log(f"upload transcription failed: {exc}")
            self.send_json(500, {"code": "transcription-failed"})
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Startup/teardown


def write_endpoint(port):
    os.makedirs(SUPPORT_DIR, exist_ok=True)
    tmp = ENDPOINT_FILE + f".tmp-{os.getpid()}"
    data = json.dumps(
        {
            "port": port,
            "token": TOKEN,
            "pid": os.getpid(),
            "version": "hex-shim-1.0",
        }
    ).encode()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.replace(tmp, ENDPOINT_FILE)
    try:
        os.chmod(ENDPOINT_FILE, 0o600)
    except OSError:
        pass


def remove_endpoint():
    try:
        with open(ENDPOINT_FILE) as f:
            data = json.load(f)
        if data.get("pid") != os.getpid() and data.get("token") != TOKEN:
            return
    except Exception:
        pass
    try:
        os.unlink(ENDPOINT_FILE)
    except OSError:
        pass


def acquire_instance_lock():
    os.makedirs(STATE_DIR, exist_ok=True)
    fd = os.open(os.path.join(STATE_DIR, "daemon.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def main():
    global STATE_DIR, RUNTIME_DIR
    os.makedirs(RUNTIME_DIR, mode=0o700, exist_ok=True)
    instance_lock = acquire_instance_lock()
    if instance_lock is None:
        log("another instance is already running; exiting")
        return 0

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    port = server.server_address[1]
    write_endpoint(port)
    log(f"listening on 127.0.0.1:{port}, endpoint {ENDPOINT_FILE}")

    def handle_signal(signum, _frame):
        log(f"signal {signum}, shutting down")
        STOP.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    threading.Thread(target=preload_vosk, name="vosk-preload", daemon=True).start()
    threading.Thread(target=expire_heartbeats, name="heartbeat-monitor", daemon=True).start()
    serving = threading.Thread(target=server.serve_forever, name="http", daemon=True)
    serving.start()

    try:
        while not STOP.wait(0.2):
            pass
    finally:
        server.shutdown()
        server.server_close()
        with STATE.lock:
            cap = STATE.active
            STATE.active = None
        if cap is not None:
            discard_capture(cap, "shutdown")
        remove_endpoint()
        log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
