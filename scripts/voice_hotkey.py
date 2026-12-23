#!/usr/bin/env python3
import json
import os
import signal
import subprocess
import time
from Xlib import X, XK, display
from Xlib.ext import record
from Xlib.protocol import rq

signal.signal(signal.SIGCHLD, signal.SIG_IGN)  # auto-reap launched dictate processes

CONFIG_FILE = os.environ.get(
    "OPENCODE_HEX_SHIM_CONFIG",
    os.path.expanduser("~/.config/opencode-hex-shim/config.json"),
)
DICTATE = os.environ.get("DICTATE_BIN") or os.path.expanduser("~/bin/dictate.py")


def shared_env():
    """Use the same LAN STT endpoint/model as the OpenCode Hex shim."""
    env = dict(os.environ)
    try:
        with open(CONFIG_FILE) as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
    urls = cfg.get("stt_urls") or []
    if urls:
        env["STT_URL"] = str(urls[0])
    if cfg.get("stt_model"):
        env["STT_MODEL"] = str(cfg["stt_model"])
    if cfg.get("language"):
        env["STT_LANG"] = str(cfg["language"])
    return env

control = display.Display()
listener = display.Display()

ctrl_keys = {
    control.keysym_to_keycode(XK.XK_Control_L),
    control.keysym_to_keycode(XK.XK_Control_R),
}

if not control.has_extension("RECORD"):
    raise SystemExit("X11 RECORD extension unavailable")

last_tap = 0.0
pressed = set()
used_with_other_key = False

def handle_record(reply):
    global last_tap, used_with_other_key

    if reply.category != record.FromServer:
        return

    data = reply.data
    while data:
        event, data = rq.EventField(None).parse_binary_value(
            data, control.display, None, None
        )

        if event.type == X.KeyPress:
            if event.detail in ctrl_keys:
                pressed.add(event.detail)
            elif pressed:
                used_with_other_key = True
                last_tap = 0.0

        elif event.type == X.KeyRelease and event.detail in ctrl_keys:
            pressed.discard(event.detail)

            if used_with_other_key:
                if not pressed:
                    used_with_other_key = False
                return

            now = time.monotonic()
            if now - last_tap <= 0.35:
                log = os.path.expanduser("~/.local/state/dictate/hotkey.log")
                os.makedirs(os.path.dirname(log), exist_ok=True)
                with open(log, "a") as out:
                    subprocess.Popen(
                        [DICTATE, "toggle", "--type"],
                        stdout=out,
                        stderr=out,
                        start_new_session=True,
                        env=shared_env(),
                    )
                last_tap = 0.0
            else:
                last_tap = now

context = control.record_create_context(
    0,
    [record.AllClients],
    [{
        "core_requests": (0, 0),
        "core_replies": (0, 0),
        "ext_requests": (0, 0, 0, 0),
        "ext_replies": (0, 0, 0, 0),
        "delivered_events": (0, 0),
        "device_events": (X.KeyPress, X.KeyRelease),
        "errors": (0, 0),
        "client_started": False,
        "client_died": False,
    }],
)

try:
    control.record_enable_context(context, handle_record)
finally:
    control.record_free_context(context)
