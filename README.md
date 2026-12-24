# OpenCode desktop voice on an old laptop — local Hex-compatible shim + LAN Whisper

Use OpenCode desktop's built-in dictation (its mic button / `Ctrl+Shift+M`) with **no cloud STT** on a laptop that can't run the official Hex binary.

The trick:

- A tiny local daemon (`hex_shim.py`) speaks Hex's local capture API so OpenCode desktop thinks Hex is running.
- The laptop's own microphone records the audio.
- The WAV is sent over your LAN to a `whisper.cpp` server running in Termux on an Android tablet (or any other local machine).
- If that server is unreachable, the daemon falls back to a local Vosk model on the laptop.
- The transcript goes back through OpenCode desktop into the composer.

Tested with OpenCode desktop **2.6.7** on x86_64 Debian 13.8 (Celeron N2840, **no AVX2**), with a tablet running Termux `whisper-server` and a local Vosk fallback.

> Unofficial community notes/code. Not affiliated with Anomaly or OpenCode.

## Why a shim?

OpenCode desktop's dictation talks to **Hex**, Anomaly's local dictation app. Hex's Linux x86_64 build requires a 2013-or-newer CPU with **AVX2**, so on older hardware it exits immediately:

```text
Hex needs a 2013 or newer processor (Intel Haswell / AMD Excavator or later) with AVX2. This PC's processor isn't supported.
```

Rather than use cloud dictation or a voice-keyboard workaround, `hex_shim.py` implements the small HTTP capture API OpenCode desktop uses. It discovers the endpoint from:

```text
$HEX_APPLICATION_SUPPORT_DIR/local-api.json
# or by default:
~/.local/share/hex/local-api.json
```

The file contains a loopback port and a random bearer token. The daemon writes it on startup (mode `0600`) and removes it on shutdown.

## Architecture

```text
┌──────────────────────────── Laptop (Linux x86_64, no AVX2) ───────────────────────────┐
│                                                                                        │
│  ┌──────────────────┐   mic click / Ctrl+Shift+M   ┌──────────────────────────────┐    │
│  │ OpenCode desktop │ ───────────────────────────► │ opencode-hex-shim.service    │    │
│  │ (Hex dictation)  │                              │                              │    │
│  │                  │ ◄─────────────────────────── │  127.0.0.1:<ephemeral>       │    │
│  └────────┬─────────┘   local HTTP API + token     │  ~/.local/share/hex/         │    │
│           │             /capabilities              │    local-api.json            │    │
│           │             /dictations/...            └───────┬──────────────┬───────┘    │
│           │                                                │              │            │
│           │                                          ┌─────▼──────┐  ┌────▼──────────┐ │
│           │                                          │  pw-record │  │ Vosk small en │ │
│           │                                          │ 16 kHz mono│  │ (fallback,    │ │
│           │                                          └─────┬──────┘  │  offline CPU) │ │
│           │                                                │ WAV     └────▲──────────┘ │
│           ▼                                                ▼              │            │
│    transcript inserted at cursor in composer ◄──── final transcript ─────┘            │
│                                                         ▲                              │
└─────────────────────────────────────────────────────────┼──────────────────────────────┘
                                                          │
                              LAN HTTP POST               │
                              /v1/audio/transcriptions    │
                              WAV + language=en           │
                                                          │
┌──────────────────────────── Android tablet (Termux) ────┴──────────────────────────────┐
│  whisper-server <tablet-lan-ip>:8178                                                    │
│  ggml-base.en-q5_1 · 4 threads · ~3.0 s for an 11 s clip                                │
└─────────────────────────────────────────────────────────────────────────────────────────┘
```

## Benchmarks

Same 11.3 s English speech clip (`jfk.wav`) through each backend:

| Backend | Time |
|---|---:|
| Android tablet `whisper-server`, `base.en-q5_1`, 4 threads (LAN) | **~3.0 s** |
| Phone A `whisper-server`, `base.en`, 4 threads (loopback) | ~5.0 s |
| Phone B `whisper-server`, `base.en`, 4 threads (loopback) | ~6.8 s |
| Laptop local Vosk `vosk-model-small-en-us-0.15` (preloaded) | ~5.7–7 s |
| Laptop local `whisper-server` `base.en`, 2 threads | >20 s (unusable) |

A typical 5 s sentence comes back in roughly 1.5 s with the tablet fast path.

## Requirements

- Linux desktop with OpenCode desktop that includes Hex dictation (tested 2.6.7).
- PipeWire (`pw-record`) or ALSA (`arecord`).
- Python 3 plus `vosk` in a venv if you want the offline fallback.
- Optional system-wide hotkey: `python3-xlib` (X11 RECORD extension), `xdotool`, and `xclip` only if you use `--copy`.
- Vosk small English model (optional but recommended fallback):
  `~/.local/share/vosk-models/vosk-model-small-en-us-0.15`
- A LAN machine running `whisper.cpp` `whisper-server` on OpenAI-compatible `/v1/audio/transcriptions`.
  The reference setup runs it in Termux on an Android tablet:

  ```bash
  whisper-server \
    --host 0.0.0.0 --port 8178 \
    --model ~/.local/share/whisper.cpp/models/ggml-base.en-q5_1.bin \
    --inference-path /v1/audio/transcriptions \
    --convert --threads 4 -l en
  ```

  **Security:** `whisper-server` as shown has no authentication. Keep it on a trusted LAN, or bind it to a specific LAN address / firewall the port. The shim's own local API is bound to `127.0.0.1` and authenticated with a random token.

## Install

1. Put the files somewhere stable, e.g. `~/CODE/opencode-hex-shim/`:

   ```bash
   mkdir -p ~/CODE/opencode-hex-shim ~/.config/opencode-hex-shim
   cp hex_shim.py ~/CODE/opencode-hex-shim/
   chmod +x ~/CODE/opencode-hex-shim/hex_shim.py
   ```

   Ensure the Python you run it with can import `vosk` (create a venv with `pip install vosk`). The script has a generic `#!/usr/bin/env python3` shebang; the systemd example invokes a chosen venv Python explicitly.

2. Create the config:

   ```bash
   cp config.example.json ~/.config/opencode-hex-shim/config.json
   ```

   Replace `192.0.2.10` (documentation placeholder) with your LAN STT host/IP, and adjust the model path/model name if desired.

3. Install the systemd user unit:

   ```bash
   cp opencode-hex-shim.service.example ~/.config/systemd/user/opencode-hex-shim.service
   # edit ExecStart path/user to match your setup
   systemctl --user daemon-reload
   systemctl --user enable --now opencode-hex-shim.service
   ```

4. If the real Hex service/autostart is installed but failing on this CPU, disable it (keep the binary so you can switch back later):

   ```bash
   systemctl --user disable --now hex.service 2>/dev/null || true
   mv ~/.config/autostart/anomaly.hex.desktop ~/.config/autostart/anomaly.hex.desktop.disabled 2>/dev/null || true
   ```

5. Verify:

   ```bash
   systemctl --user status opencode-hex-shim.service
   journalctl --user -u opencode-hex-shim.service -f
   cat ~/.local/share/hex/local-api.json   # should contain port/token/pid
   ```

6. In OpenCode desktop, click the composer mic or press **Ctrl+Shift+M** (macOS: `Cmd+Shift+M`; OpenCode's Hex dictation shortcut). Press/click again or hit Send/Enter to finish. The transcript lands at the cursor.

## OpenCode TUI plugin (`Alt+D` / `/dictate`)

The terminal UI has no built-in microphone capture. A small TUI plugin fills that gap: it toggles the same `dictate.py`, uses the same shared shim config (tablet Whisper with local Vosk fallback), and inserts the transcript directly into the focused TUI prompt — no `xdotool` or terminal-focus tricks needed.

Tested on OpenCode TUI **2.6.7** with a real laptop microphone, tablet Whisper, and direct prompt insertion.

### Install

```bash
mkdir -p ~/.config/opencode/plugins/voice-dictate
cp tui/voice-dictate/tui.ts ~/.config/opencode/plugins/voice-dictate/tui.ts
```

OpenCode discovers plugin directories under `~/.config/opencode/plugins/` automatically. Restart existing TUI sessions to load it; new TUI sessions pick it up at startup.

### Use

- **`Alt+D`** — start recording; press again to stop and insert the transcript at the prompt cursor.
- **`/dictate`** (or `/voice`) — same toggle from the prompt.
- **Command palette → “Dictate”** — same command.

The plugin runs `~/bin/dictate.py start` / `stop` (override with `DICTATE_BIN`), reads `stt_urls[0]`, `stt_model`, and `language` from `~/.config/opencode-hex-shim/config.json` (`OPENCODE_HEX_SHIM_CONFIG` overrides), and scopes recording state under `$XDG_RUNTIME_DIR`. It inserts via OpenTUI's `renderer.currentFocusedEditor.insertText`, falling back to the client's `tui.appendPrompt` if available. Errors/status appear as TUI toasts; minimal logs go to `~/.local/state/opencode-voice-tui/plugin.log` (no transcript text is logged).

Requirements: the TUI plugin and `dictate.py` for your platform; `XDG_RUNTIME_DIR` (or Termux `TMPDIR`) must point at a writable runtime directory.

### Android / Termux

The same TUI plugin works on an Android device inside Termux, using the device microphone:

1. Install Termux:API (the app) and the helper package:
   ```bash
   pkg install -y termux-api
   ```
   Grant Termux:API microphone permission (and make sure `termux-microphone-record -i` answers).
2. Use the Termux recorder script as `~/bin/dictate.py`:
   ```bash
   mkdir -p ~/bin ~/.config/opencode/plugins/voice-dictate ~/.config/opencode-hex-shim
   cp scripts/dictate-termux.py ~/bin/dictate.py
   cp tui/voice-dictate/tui.ts ~/.config/opencode/plugins/voice-dictate/tui.ts
   chmod +x ~/bin/dictate.py
   ```
3. Configure the local Termux Whisper server (or another reachable LAN endpoint):
   ```json
   {"stt_urls": ["http://127.0.0.1:8178"], "stt_model": "whisper-1", "language": "en"}
   ```
   `dictate-termux.py` records with `termux-microphone-record` (AAC), converts to 16 kHz mono WAV with `ffmpeg`, and posts to the configured Whisper endpoint. If `127.0.0.1:8178` is not running and `~/whisper-server` plus a model (`ggml-base.en*.bin`) exist, it starts a loopback `whisper-server` automatically and retries.
4. Start the TUI (`opencode`) on the device. Press **`Alt+D`** (external keyboard) or type **`/dictate`** to toggle recording; the transcript is inserted into the TUI prompt.

Tested on the tablet, S10, and Pixel Termux (OpenCode 2.6.7, Python 3.14, ffmpeg, `termux-api` 0.60.1). The app’s own Android mic button continues to use its native on-device engine (Marmalade / sherpa), independent of this TUI path. After you stop recording, the toast changes from `Transcribing…` to `Dictated (N chars)` once the text is inserted; restart the TUI after updating `tui.ts` so it loads the new plugin.

## Same STT for any app (system-wide double-Ctrl)

The same tablet endpoint and Vosk fallback can also power dictation in **every** app, not just OpenCode desktop. A small X11 global listener watches for a quick double-tap of **Ctrl**:

1. Double-tap Ctrl in any text field → records from the laptop mic.
2. Speak.
3. Double-tap Ctrl again → sends the WAV to the same tablet `whisper-server`, then types the transcript at the cursor with `xdotool` (or `wtype` on Wayland).

It reads the same `~/.config/opencode-hex-shim/config.json` (`stt_urls[0]`, `stt_model`, `language`), so changing the backend in one place updates both OpenCode and the system hotkey. If the tablet fails, `dictate.py` falls back to the local Vosk model.

### Install the hotkey

Prerequisites: `python3-xlib` (Xlib + RECORD extension), `xdotool`, and `pw-record` or `arecord`.

```bash
mkdir -p ~/bin ~/.local/bin
cp scripts/dictate.py ~/bin/dictate.py
cp scripts/voice_hotkey.py ~/.local/bin/voice_hotkey.py
chmod +x ~/bin/dictate.py ~/.local/bin/voice_hotkey.py

cp systemd/voice-hotkey.service.example ~/.config/systemd/user/voice-hotkey.service
systemctl --user daemon-reload
systemctl --user enable --now voice-hotkey.service
```

Useful commands:

```bash
# One-shot dictation / type into focused window
~/bin/dictate.py once --seconds 5 --type

# Toggle from a terminal
~/bin/dictate.py toggle --type

# Check the hotkey service
systemctl --user status voice-hotkey.service
journalctl --user -u voice-hotkey.service -f
```

The listener is tested on X11 (MATE). On Wayland compositors, bind `dictate.py toggle --type` to a compositor shortcut instead and make sure `wtype` (and `wl-copy` for `--copy`) is installed. `--type` uses `xdotool` on X11 with a 12 ms per-character delay (slower typing avoids dropped characters on slower desktops).

The hotkey file is named `voice_hotkey.py` here; the public code uses `~`/`$DICTATE_BIN` rather than any machine-specific paths. Override the shared config path with `OPENCODE_HEX_SHIM_CONFIG` if needed.

## Configuration (`~/.config/opencode-hex-shim/config.json`)

```json
{
  "stt_urls": ["http://192.0.2.10:8178"],
  "stt_model": "whisper-1",
  "language": "en",
  "local_vosk_model": "~/.local/share/vosk-models/vosk-model-small-en-us-0.15",
  "preload_vosk": true,
  "heartbeat_timeout": 10.0,
  "min_duration": 0.25
}
```

- `stt_urls`: ordered list of OpenAI-compatible base URLs or full `/v1/audio/transcriptions` URLs. First successful response wins.
- `stt_model` / `language`: forwarded form fields (`whisper-1`, `en`; set `language` to `"auto"` to omit it).
- `local_vosk_model`: path to a Vosk model directory used when all remote endpoints fail.
- `preload_vosk`: load the Vosk model at daemon startup in a background thread.
- `heartbeat_timeout`: drop a capture if OpenCode stops heartbeating (Hex protocol uses ~3 s heartbeats).
- `min_duration`: recordings shorter than this return an empty transcript.

Environment overrides:

- `HEX_SHIM_STT_URLS` — comma-separated endpoint list.
- `HEX_SHIM_LOCAL_VOSK_MODEL` — local model path.
- `HEX_APPLICATION_SUPPORT_DIR` — where `local-api.json` lives (default `~/.local/share/hex`).
- `XDG_CONFIG_HOME`, `XDG_STATE_HOME`, `XDG_RUNTIME_DIR` — standard XDG locations.

## Hex API implemented

OpenCode desktop's client reads `local-api.json`, checks the endpoint (port/token), and uses Hex's capture API:

| Method & path | Purpose |
|---|---|
| `GET /capabilities` | `{"serviceCapture": true, "dictationPartials": false}` |
| `GET /models` | model list compatibility |
| `POST /dictations` | start recording; returns `{"id": <n>, "ownerToken": "<hex>"}` |
| `POST /dictations/<id>/heartbeat` | keep capture alive (`x-hex-dictation-token` header) |
| `GET /dictations/<id>/partials` | empty SSE stream (partials disabled; final transcript comes from `/finish`) |
| `POST /dictations/<id>/finish` | stop recording, transcribe, return `{"transcript": "..."}` |
| `POST /dictations/<id>/cancel` | discard recording |
| `POST /transcriptions?model=...` | raw WAV upload compatibility endpoint |

All requests require `Authorization: Bearer <token>`. Per-capture endpoints also require `x-hex-dictation-token: <ownerToken>`.

## Privacy and security

- Audio is recorded on the laptop and sent only to the configured LAN STT endpoint(s).
- No cloud services or API keys are involved.
- The local shim listens only on `127.0.0.1` and authenticates with a random token; `local-api.json` is mode `0600`.
- `whisper-server` on your LAN is unauthenticated by default — treat the LAN as trusted or add firewall rules / an authenticating reverse proxy.
- Temporary WAVs live under `$XDG_RUNTIME_DIR/opencode-hex-shim/` and are deleted after finish/cancel.

## Troubleshooting

- **TUI dictation**: check `~/.local/state/opencode-voice-tui/plugin.log` for start/stop/insert results (no transcript text is logged). If the prompt isn't focused, the plugin shows a warning toast with the transcript instead of inserting. Restart existing TUI sessions after changing `tui.ts`.
- **Android TUI `Could not start recording`**: install the Termux:API app and `pkg install termux-api`, grant the Termux:API microphone permission, and confirm `termux-microphone-record -i` answers. Ensure `ffmpeg` is installed for the AAC→16 kHz WAV conversion.
- **Android app mic (Marmalade/sherpa) cuts off or fails**: the app button uses Android's `SpeechRecognizer` service, not the shim. On memory-tight Samsung devices, Samsung Freecess can freeze the recognizer mid-dictation and an idle local `llama-server` can hold several GB of RAM and push the speech model into swap. Free RAM, whitelist the speech service from Freecess/device-idle, and keep only the lightweight `whisper-server` warm.
- **`Dictation isn't available for your language yet` on Android**: force-stopping the speech app can reset Android's default `voice_recognition_service` (Secure setting) to Google TTS, which doesn't support dictation. Reselect/reopen the on-device recognizer (e.g. Marmalade) rather than force-stopping it.
- **No mic shown / Ctrl+Shift+M does nothing**: confirm `~/.local/share/hex/local-api.json` exists and the daemon log says `listening`. Restart OpenCode desktop once after enabling the service; it watches `~/.local/share/hex` but a fresh start is the simplest check.
- **Mic appears, but fails with "Hex isn't running"**: the endpoint file may be stale. Restart the shim service.
- **Slow (~6 s for 11 s audio)**: it fell back to local Vosk; check why the tablet endpoint failed in `journalctl --user -u opencode-hex-shim.service`.
- **Empty transcript**: the recording was silent/very short or the model heard nothing; the daemon returns `{"transcript": ""}` and OpenCode shows "Hex heard nothing".
- **System-wide double-Ctrl does nothing**: check `systemctl --user status voice-hotkey.service` and `~/.local/state/dictate/hotkey.log`. It needs an X11 session with the RECORD extension (XWayland may not expose global keys reliably; use a compositor shortcut on Wayland).
- **OpenCode update breaks dictation**: Hex's internal API may change. Check the OpenCode repo's `packages/desktop/crates/hex-client` for the current protocol.

## Restore real Hex (on AVX2-capable hardware)

```bash
systemctl --user disable --now opencode-hex-shim.service
systemctl --user enable --now hex.service
cp ~/.config/autostart/anomaly.hex.desktop.disabled ~/.config/autostart/anomaly.hex.desktop
```

The real Hex binary/installer is untouched by this project.

## Related / credits

- [OpenCode](https://github.com/anomalyco/opencode) — desktop app whose Hex dictation integration this bridges.
- [Hex](https://github.com/anomalyco/hex) — the original local dictation app (MIT).
- [whisper.cpp](https://github.com/ggerganov/whisper.cpp) — `whisper-server` on the LAN host.
- [Vosk](https://alphacephei.com/vosk/) — offline fallback recognizer.
- Android-12 port notes for the mobile side of this setup: [samthetechie/opencode-android-12-s10](https://github.com/samthetechie/opencode-android-12-s10).

## License

MIT — see [LICENSE](LICENSE).
