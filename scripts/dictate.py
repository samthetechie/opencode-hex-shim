#!/usr/bin/env python3
"""dictate.py -- capture mic audio in Python, transcribe (local Vosk by default,
or an OpenAI-compatible STT endpoint), and print or type the text.

Environment:
  STT_URL    unset / "local" / "vosk" -> offline Vosk model (fast on weak CPUs)
             or a base URL / full endpoint:
             - http://host:8080                  -> /v1/audio/transcriptions
             - http://host:8080/v1               -> /v1/audio/transcriptions
             - http://host:8080/inference        -> used as-is (whisper.cpp default path)
  STT_MODEL  model field sent to the server.  Default: whisper-1
  STT_LANG   language code, or "auto" to omit.  Default: en
  STT_KEY    optional Bearer token.

Usage:
  dictate.py once [--seconds N] [--type] [--keep]   record then transcribe
  dictate.py start | stop | toggle                  two-press hotkey flow
  dictate.py toggle --type                          also paste into focused window

Recorder: pw-record (PipeWire) if present, otherwise arecord (ALSA).
"""
import argparse, fcntl, json, os, shutil, signal, subprocess, sys, time, uuid, wave
import urllib.request, urllib.error

RUNTIME = os.path.join(
    os.environ.get("XDG_RUNTIME_DIR") or "/tmp", f"dictate-{os.getuid()}"
)
STATE = os.path.join(RUNTIME, "state.json")


def mkdir_runtime():
    os.makedirs(RUNTIME, mode=0o700, exist_ok=True)


def recorder_cmd(path):
    if shutil.which("pw-record"):
        return ["pw-record", "--rate", "16000", "--channels", "1",
                "--format", "s16", path]
    if shutil.which("arecord"):
        return ["arecord", "-q", "-f", "S16_LE", "-r", "16000", "-c", "1",
                "-t", "wav", path]
    sys.exit("dictate: neither pw-record nor arecord found")


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except Exception:
        return None


def save_state(st):
    mkdir_runtime()
    with open(STATE, "w") as f:
        json.dump(st, f)


def clear_state():
    try:
        os.unlink(STATE)
    except FileNotFoundError:
        pass


MAX_SECONDS = 120


def acquire_lock():
    """One toggle/stop at a time; extra hotkey taps while busy are ignored."""
    mkdir_runtime()
    fd = os.open(os.path.join(RUNTIME, "lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        sys.exit(0)
    return fd


def start_recording():
    st = load_state()
    if st and pid_alive(st["pid"]):
        print("dictate: already recording", file=sys.stderr)
        return
    if st:                                   # stale state from a dead recorder
        clear_state()
        try:
            os.unlink(st["wav"])
        except OSError:
            pass
    mkdir_runtime()
    wav = os.path.join(RUNTIME, f"rec-{int(time.time())}.wav")
    p = subprocess.Popen(recorder_cmd(wav), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    save_state({"pid": p.pid, "wav": wav, "started": time.time()})
    # wait briefly until the recorder actually created the file
    for _ in range(20):
        if os.path.exists(wav) and os.path.getsize(wav) > 44:
            break
        if p.poll() is not None:
            sys.exit("dictate: recorder exited immediately")
        time.sleep(0.05)
    print(f"dictate: recording -> {wav}", file=sys.stderr)


def stop_recording():
    st = load_state()
    if not st:
        print("dictate: not recording", file=sys.stderr)
        return None
    pid, wav = st["pid"], st["wav"]
    if pid_alive(pid):
        os.kill(pid, signal.SIGINT)          # pw-record/arecord finalize header
        for _ in range(60):
            if not pid_alive(pid):
                break
            time.sleep(0.05)
        else:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    clear_state()
    if not os.path.exists(wav) or os.path.getsize(wav) <= 44:
        print("dictate: empty recording", file=sys.stderr)
        return None
    try:
        with wave.open(wav) as w:
            dur = w.getnframes() / w.getframerate()
        if dur > MAX_SECONDS:
            print(f"dictate: recording too long ({dur:.0f}s > {MAX_SECONDS}s), discarded",
                  file=sys.stderr)
            os.unlink(wav)
            return None
    except Exception:
        pass
    return wav


def endpoint():
    url = (os.environ.get("STT_URL") or "http://127.0.0.1:8080").rstrip("/")
    if url.endswith("/inference") or url.endswith("/audio/transcriptions"):
        return url
    if url.endswith("/v1"):
        return url + "/audio/transcriptions"
    return url + "/v1/audio/transcriptions"


def multipart(fields, filename, filebytes):
    boundary = "----dictate" + uuid.uuid4().hex
    out = bytearray()
    for k, v in fields.items():
        out += f"--{boundary}\r\n".encode()
        out += f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode()
        out += str(v).encode() + b"\r\n"
    out += f"--{boundary}\r\n".encode()
    out += f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode()
    out += b"Content-Type: audio/wav\r\n\r\n" + filebytes + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


VOSK_MODEL = os.path.expanduser(
    "~/.local/share/vosk-models/vosk-model-small-en-us-0.15")


def transcribe_vosk(wav_path):
    from vosk import Model, KaldiRecognizer, SetLogLevel
    SetLogLevel(-1)
    model = Model(VOSK_MODEL)
    with wave.open(wav_path, "rb") as w:
        rec = KaldiRecognizer(model, w.getframerate())
        parts = []
        while data := w.readframes(4000):
            if rec.AcceptWaveform(data):
                parts.append(json.loads(rec.Result()).get("text", ""))
        parts.append(json.loads(rec.FinalResult()).get("text", ""))
    return " ".join(p for p in parts if p).strip()


def transcribe_remote(wav_path):
    with open(wav_path, "rb") as f:
        audio = f.read()
    fields = {
        "model": os.environ.get("STT_MODEL", "whisper-1"),
        "response_format": "json",
        "temperature": "0",
    }
    lang = os.environ.get("STT_LANG", "en")
    if lang and lang.lower() != "auto":
        fields["language"] = lang
    body, ctype = multipart(fields, "audio.wav", audio)
    headers = {"Content-Type": ctype, "Accept": "application/json"}
    key = os.environ.get("STT_KEY")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(endpoint(), data=body, headers=headers,
                                 method="POST")
    timeout = float(os.environ.get("STT_TIMEOUT", "30"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            ctype = r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} from {endpoint()}: "
                           f"{e.read()[:200].decode(errors='replace')}")
    except Exception as e:
        raise RuntimeError(f"cannot reach {endpoint()}: {e}")
    if "json" in ctype or raw[:1] in (b"{", b"["):
        data = json.loads(raw)
        text = data.get("text", "") if isinstance(data, dict) else ""
    else:
        text = raw.decode(errors="replace")
    return text.strip()


def transcribe(wav_path):
    url_env = (os.environ.get("STT_URL") or "").strip().lower()
    if url_env in ("", "local", "vosk", "offline"):
        return transcribe_vosk(wav_path)
    try:
        return transcribe_remote(wav_path)
    except Exception as e:
        if os.environ.get("STT_NO_FALLBACK"):
            sys.exit(f"dictate: {e}")
        print(f"dictate: {e}; falling back to local Vosk", file=sys.stderr)
        return transcribe_vosk(wav_path)


def deliver(text, do_type=False, do_copy=False):
    if not text:
        print("dictate: (empty transcript)", file=sys.stderr)
        return
    print(text, flush=True)
    if do_copy:
        for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"]):
            if shutil.which(cmd[0]):
                subprocess.run(cmd, input=text.encode())
                break
    if do_type:
        typed = False
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wtype"):
            subprocess.run(["wtype", "--", text]); typed = True
        elif os.environ.get("DISPLAY") and shutil.which("xdotool"):
            subprocess.run(["xdotool", "type", "--clearmodifiers", "--delay", "12",
                            "--", text]); typed = True
        elif shutil.which("ydotool"):
            subprocess.run(["ydotool", "type", "--", text]); typed = True
        if not typed and (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
            print("dictate: no typing tool (wtype/xdotool/ydotool) found",
                  file=sys.stderr)


def cmd_once(args):
    mkdir_runtime()
    wav = os.path.join(RUNTIME, f"rec-{int(time.time())}.wav")
    p = subprocess.Popen(recorder_cmd(wav), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    secs = args.seconds if args.seconds is not None else getattr(args, "seconds_pos", None)
    if secs is None:
        if sys.stdin.isatty():
            try:
                input("dictate: recording... press Enter to stop ")
            except (KeyboardInterrupt, EOFError):
                pass
        else:
            secs = 5
    if secs is not None:
        try:
            time.sleep(secs)
        except KeyboardInterrupt:
            pass
    p.send_signal(signal.SIGINT)
    try:
        p.wait(timeout=3)
    except subprocess.TimeoutExpired:
        p.kill()
    finish(wav, args)


def cmd_toggle(args):
    st = load_state()
    if st and pid_alive(st["pid"]):
        wav = stop_recording()
        if wav:
            finish(wav, args)
    else:
        start_recording()


def cmd_start(_args):
    start_recording()


def cmd_stop(args):
    wav = stop_recording()
    if wav:
        finish(wav, args)


def finish(wav, args):
    dur = 0.0
    try:
        with wave.open(wav) as w:
            dur = w.getnframes() / w.getframerate()
    except Exception:
        pass
    if dur < 0.25:
        print(f"dictate: recording too short ({dur:.2f}s)", file=sys.stderr)
        if not args.keep:
            os.unlink(wav)
        return
    text = transcribe(wav)
    if not args.keep:
        os.unlink(wav)
    deliver(text, do_type=args.type, do_copy=args.copy)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("once", "start", "stop", "toggle"):
        sp = sub.add_parser(name)
        if name == "once":
            sp.add_argument("seconds_pos", nargs="?", type=float, default=None,
                            help="record for N seconds (same as --seconds)")
        sp.add_argument("--seconds", type=float, default=None,
                        help="record for N seconds instead of until stop (once)")
        sp.add_argument("--type", action="store_true",
                        help="type the text into the focused window")
        sp.add_argument("--copy", action="store_true",
                        help="also put the text on the clipboard")
        sp.add_argument("--keep", action="store_true", help="keep wav file")
    args = ap.parse_args()
    lock = None
    if args.cmd in ("start", "stop", "toggle"):
        lock = acquire_lock()  # held until process exit
    {"once": cmd_once, "start": cmd_start, "stop": cmd_stop,
     "toggle": cmd_toggle}[args.cmd](args)


if __name__ == "__main__":
    main()
