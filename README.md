# Ubuntu Gemini Voice Agent (`ubuntu-gemini-app`)

A local, hands-free voice agent for **Ubuntu (GNOME / Wayland)** powered by the **Gemini Live API (`gemini-4-live`)**. Say *"Hey Jarvis"* (or press a GNOME hotkey) to talk naturally with Gemini, interrupt mid-sentence, control your PC, launch native and web apps, manage Google Workspace, and automate web pages—with built-in spoken confirmation guardrails before any high-impact action runs.

## Highlights

- **Direct Real-Time Voice (`gemini-4-live` over `v1beta`):** Streams 16 kHz PCM audio in and 24 kHz PCM audio out over a single WebSocket—no slow STT → LLM → TTS waterfall.
- **Zero-Cost Idle Standby & Push-to-Talk (PTT):** Runs an offline **openWakeWord** ONNX model (`hey_jarvis` by default) locally, or switch to `ACTIVATION_MODE=push_to_talk` for zero wake-word CPU overhead. Supports Gemini Live manual VAD (`activity_start` / `activity_end`) via both GNOME-friendly toggle (`ubuntu-gemini-app ptt toggle`, e.g. `Super+Shift+Space`) and true hold-to-talk (`ptt press` / `ptt release` and the GTK4 pill `PTT` button).
- **GTK4 + Libadwaita Preferences Window & Runtime Switching:** Open **Preferences…** from the Top Bar menu (or run `ubuntu-gemini-app preferences`) to configure voice, thinking level, activation mode, echo protection, confirmation TTL, allowed directories, and inspect MCP servers, usage, and recent tool audit entries—persisted safely to `~/.config/ubuntu-gemini-app/preferences.toml` (`0600`) without ever rewriting `.env`. You can also switch voice, thinking level, or echo protection mid-conversation by voice (`set_voice`, `set_thinking_level`, `set_echo_protection`).
- **Structured Tool Audit Log & Live API Usage Meter:** Automatically logs every tool call with timing, risk tier, outcome, and recursive secret redaction to `~/.local/share/ubuntu-gemini-app/audit.db` (`0600`), and records per-session duration and Gemini Live `usage_metadata` token counts to `~/.local/share/ubuntu-gemini-app/usage.db` (`0600`)—visible in the Top Bar menu, Preferences window, and `ubuntu-gemini-app audit` / `usage` CLI commands.
- **Speaker Echo Protection & Smart PipeWire Audio:** Pairs PipeWire WebRTC acoustic echo cancellation (`libpipewire-module-echo-cancel`) with a playback-aware RMS barge-in gate, automatically detects wired/Bluetooth headphones (`AUTO_DETECT_HEADPHONES=true`) to unlock zero-gate full-duplex mode, and automatically ducks (`AUTO_DUCK_MEDIA=duck`, `DUCK_VOLUME_PERCENT=20`) or pauses (`AUTO_DUCK_MEDIA=pause`) background music while you talk—restoring exact volumes on exit.
- **Screen & Browser-Tab Vision:** Captures full Ubuntu Wayland desktop screenshots (via XDG Desktop Portal with `gnome-screenshot`/`grim` fallbacks) or the active Chrome / `web-to-app` tab via the Chrome Extension Bridge (`capture_screen`, `capture_browser_tab`), plus optional 1 FPS live screen sharing (`toggle_screen_share` or the Top Bar **Share Screen** menu item).
- **Built-In Google Search Grounding:** Answers live weather, news, sports, docs, and web queries natively inside `gemini-4-live` (`ENABLE_GOOGLE_SEARCH=true`) without opening Chrome.
- **Persistent Personal Memory:** Stores durable facts and preferences locally in a `0600`-permission SQLite database (`~/.local/share/ubuntu-gemini-app/memory.db`), injects recent memories into every session prompt, and exposes voice tools (`remember_fact`, `recall_memories`, `forget_memory`) plus `ubuntu-gemini-app memory` CLI commands.
- **Persistent Transcript History & "Continue Last Chat":** Records conversation turns and tool activity locally in a `0600`-permission SQLite database (`~/.local/share/ubuntu-gemini-app/history.db`, retaining up to `HISTORY_MAX_SESSIONS=100` sessions). Resume your previous conversation seamlessly via `ubuntu-gemini-app continue`, the Top Bar menu, or the Companion Window—or ask Gemini *"What did we just talk about?"* (`get_recent_transcript`).
- **GTK4 + Libadwaita Companion Activity Window & Visual SafetyGate:** Open **Open Activity & Captions** from the Ubuntu Top Bar (or automatically when `AUTO_SHOW_CONFIRM_CARD=true` and a confirmation is pending) to view live captions, click one-click **Open** / **Copy** chips for URLs, code snippets, and file paths, browse recent history, and click **Approve** or **Cancel** directly on pending `SafetyGate` actions (synced immediately back to the active Live session).
- **Voice Dictation ("Polish & Paste"):** Powered by `gemini-transcribe-live-1` in `SMART` mode for crisp, filler-free dictation into any Ubuntu app via `ubuntu-gemini-app dictate` (or `Super+Shift+D`), copying to Wayland clipboard (`wl-copy`) with a desktop notification—or optionally typing via `ydotool`/`wtype` (`DICTATION_DELIVERY=type`) with automatic clipboard fallback.
- **Ubuntu Top Bar Indicator & Unix IPC:** Lives cleanly in GNOME's Top Bar (`StatusNotifierItem` / `DBusMenu`, zero Dock/taskbar icon) with live state-colored sparkle icons (`Idle`, `Listening`, `Thinking`, `Speaking`, `Confirming`, `Muted`), a live daily usage summary line (`Usage today: X.X min · X.Xk tok`), dropdown controls (`Talk Now`, `Continue Last Chat`, `Dictate Text`, `Open Activity & Captions`, `Mute`, `Share Screen` / `Stop Screen Share`, `Stop`, `Preferences…`, `Restart`, plus quick **✓ Approve** / **✕ Cancel** items whenever a confirmation is active), and an optional floating GTK4 pill (`UI_MODE=pill`) with click-to-talk and hold-to-talk `PTT` buttons.
- **Configurable Voice Routines (Macros):** Define multi-step voice macros in `~/.config/ubuntu-gemini-app/config.toml` under `[routines.<slug>]` (coexisting cleanly with `[mcp_servers.*]`), or use the 3 built-in defaults (`focus_mode`, `morning_briefing`, `end_of_day`). `run_routine` aggregates `SafetyGate` risk across every step—staging a single combined confirmation token whenever any step is `CONFIRM_REQUIRED`—and skips unavailable/unconfigured tools gracefully.
- **Proactive Spoken Reminders, Timers & Meeting Heads-Up:** Persistent reminders (`~/.local/share/ubuntu-gemini-app/reminders.json`, `0600` permissions) survive daemon restarts, finished timers speak aloud, and an optional Google Calendar watcher announces meetings starting within `CALENDAR_ALERT_LEAD_MINUTES` (default `5` min) once per event—at zero idle WebSocket cost, routing into an active Live session when talking and respecting Mute and GNOME Do Not Disturb (`PROACTIVE_RESPECT_DND=true`).
- **94 Built-In Tools Across 7 Layers:**
  - **Runtime Preferences, Voice Routines & Persistent Reminders:** Runtime voice/thinking/echo controls (`get_agent_settings`, `set_voice`, `set_thinking_level`, `set_echo_protection`), declarative multi-step macros (`list_routines`, `run_routine`, `create_routine`, `delete_routine`), and restart-safe spoken reminders (`set_reminder`, `list_reminders`, `cancel_reminder`).
  - **Screen & Tab Vision:** On-demand desktop/tab visual inspection (`capture_screen`, `capture_browser_tab`) and periodic live screen sharing (`toggle_screen_share`).
  - **Personal Memory & Transcript History:** Local SQLite cross-session memory (`remember_fact`, `recall_memories`, `forget_memory`) and recent conversation transcript lookup (`get_recent_transcript`).
  - **App Launcher & Window / Workspace Control:** Indexes native `.desktop` apps and `web-to-app` web apps with fuzzy matching (`open_app`, `list_running_apps`, `close_app`, `close_all_apps`), plus multi-backend GNOME Wayland (`window-calls` D-Bus) / X11 (`wmctrl`) window & workspace controls (`get_workspace_info`, `list_windows`, `focus_window`, `minimize_window`, `switch_workspace`, `move_window_to_workspace`).
  - **Ubuntu System, Audio, Focus & Power Controls:** Speaker volume/mute (`wpctl`), PipeWire output/input device switching (`list_audio_devices`, `set_audio_device`), GNOME dark mode & Night Light (`set_dark_mode`, `set_night_light`), Do Not Disturb (`get_do_not_disturb`, `set_do_not_disturb`), power profiles & UPower/sysfs battery status (`get_power_status`, `set_power_profile`), lock screen (`lock_screen`), confirmation-gated suspend/reboot/poweroff (`system_power_action`), display brightness (GNOME D-Bus / `brightnessctl`), Wi-Fi (`nmcli`), Bluetooth (`bluetoothctl`), MPRIS media playback (Spotify, Chrome/YouTube Music, VLC), and countdown timers (`notify-send`).
  - **Scoped Local Files, XDG Trash & Wayland Clipboard:** Search, read, write, move, safely trash/restore (`delete_file` via `gio trash` by default, `list_trash`, `restore_trashed_file`) strictly within configured directories (`~/Documents`, `~/Downloads`, `~/Desktop`), plus `wl-paste` / `wl-copy`.
  - **Google Workspace (Optional OAuth2):** Gmail, Google Calendar, Google Drive, Google Docs, and Google Tasks with GNOME Keyring token storage.
  - **Live Chrome Extension Bridge (+ Optional CDP Fallback):** A local Manifest V3 Chrome extension (`chrome-extension/`) connected via Chrome Native Messaging over a `0600` Unix domain socket (zero TCP ports) lets the agent inspect and operate directly inside your existing Google Chrome tabs and `web-to-app` app windows (YouTube Music, Google Keep, Flights, etc.)—including Shadow DOM / Polymer SPAs—without ever launching a separate Chrome browser. Optional Playwright/CDP isolated mode remains available via `BROWSER_BACKEND=cdp`.
  - **Pluggable Native Adapters & Optional MCP Bridge:** Includes a safety-gated shell runner, MPRIS media controls, GNOME utility shortcuts, and support for connecting local stdio MCP servers via `config.toml`.

## Architecture

```mermaid
flowchart TD
    Mic["Microphone (PipeWire)"] --> Wake["Offline Wake Word (openWakeWord ONNX)"]
    Hotkey["GNOME Shortcut / IPC"] --> Daemon["VoiceAgentDaemon"]
    Wake --> Daemon
    Daemon --> UI["Top Bar Indicator / GTK4 Pill"]
    Daemon <--> Audio["Bidirectional PCM Stream + Echo Guard"]
    Audio <--> Live["Gemini 4 Live WebSocket (v1beta)"]
    Live <--> Gate["ToolRegistry & SafetyGate"]
    Gate --> Apps["Desktop & WebToApp Launcher"]
    Gate --> Sys["Ubuntu Controls (wpctl, nmcli, D-Bus, MPRIS)"]
    Gate --> Files["Scoped Local Files & Wayland Clipboard"]
    Gate --> GWS["Google Workspace (Gmail, Cal, Drive, Docs, Tasks)"]
    Gate --> Vision["Screen & Browser-Tab Vision (XDG Portal / Chrome Bridge)"]
    Gate --> Memory["Local SQLite Personal Memory (0600)"]
    Gate --> Browser["Chrome MV3 Extension Bridge (Native Messaging / 0600 Unix Socket) + Native & MCP Adapters"]
```

## Safety Model

Every tool declares a risk tier enforced by `SafetyGate` (`src/ubuntu_gemini_app/safety/gate.py`):

| Tier | Behavior | Examples |
| :--- | :--- | :--- |
| `READ` | Runs immediately | Check volume, list audio devices (`list_audio_devices`), check Do Not Disturb / power & battery (`get_do_not_disturb`, `get_power_status`), inspect windows/workspaces (`list_windows`, `get_workspace_info`), list trash (`list_trash`), list routines/reminders (`list_routines`, `list_reminders`), read-only routines, search files/emails, list calendar events, capture screen/tab (`capture_screen`, `capture_browser_tab`), search memories (`recall_memories`), read-only shell commands (`ls`, `df`, `git status`) |
| `SAFE_MUTATE` | Runs immediately | Open or close apps/tabs (`open_app`, `close_app`, `close_all_apps`, `browser_close_tab`), switch audio output/input (`set_audio_device`), toggle Do Not Disturb / Night Light / dark mode / power profile / lock screen, focus/minimize windows or switch workspaces, restore trashed files (`restore_trashed_file`), create routines (`create_routine`), run safe routines (`run_routine`), schedule/cancel reminders (`set_reminder`, `cancel_reminder`), adjust volume, toggle screen sharing (`toggle_screen_share`), save/forget personal memories (`remember_fact`, `forget_memory`), create a Gmail draft, add a solo calendar event or task |
| `CONFIRM_REQUIRED` | Pauses and stages a short-lived token (60 s TTL), displays the exact action on the status pill, and requires explicit verbal confirmation (*"yes"*) before executing | `system_power_action` (`suspend` / `reboot` / `poweroff`), `delete_routine`, any `run_routine` containing a `CONFIRM_REQUIRED` step (combined into one confirmation), `delete_file` (moves to XDG Trash by default, or permanently unlinks when `permanent=true`), `gmail_send`, `gmail_send_draft`, `calendar_delete_event`, calendar invites with attendees, `docs_replace_all`, mutating/piped shell commands, high-impact browser clicks (`send`/`submit`/`purchase`/`delete`), browser `submit`/`evaluate` |

## Requirements

- **OS:** Ubuntu with GNOME / Wayland and PipeWire (tested on Ubuntu 26.04.1 LTS / GNOME Shell 50.1)
- **Tools:** [`uv`](https://docs.astral.sh/uv/) (manages Python 3.12 automatically), PipeWire/Pulse CLI (`parec`, `pacat`, `wpctl`), `nmcli`, `gsettings`, `wl-clipboard` (`wl-copy`, `wl-paste`)
- **API Key:** A [Google Gemini API key](https://aistudio.google.com/apikey) (`GEMINI_API_KEY`)
- **Optional:** Google Chrome (for CDP browser automation) and a Google Cloud Desktop OAuth client JSON (for Gmail/Calendar/Drive/Docs/Tasks)

## Quick Start

1. **Clone and install dependencies (Python 3.12 via `uv`):**
   ```bash
   git clone https://github.com/orhunakkan/ubuntu-gemini-app.git
   cd ubuntu-gemini-app
   uv sync --python 3.12
   ```

2. **Configure `.env`:**
   ```bash
   cp .env.example .env
   ```
   Edit `.env` and set your `GEMINI_API_KEY`.

3. **Enable PipeWire Echo Cancellation (recommended if using speakers instead of headphones):**
   ```bash
   uv run ubuntu-gemini-app setup-aec
   systemctl --user restart pipewire pipewire-pulse
   ```

4. **Check your environment:**
   ```bash
   uv run ubuntu-gemini-app check
   ```

5. **Run interactively or install with login autostart:**
   ```bash
   # Run in foreground:
   uv run ubuntu-gemini-app run

   # Or install globally (~/.local/bin/ubuntu-gemini-app), add the Ubuntu app launcher,
   # and enable systemd --user autostart at login:
   ./scripts/install.sh
   ```
   Say **"Hey Jarvis"** (or click **Talk** on the floating pill) to start speaking. To uninstall the desktop launcher and autostart service later, run `./scripts/uninstall.sh`.

## Optional Integrations

### Live Chrome Extension Bridge (Main Chrome + `web-to-app` Windows)
Operate directly inside your signed-in Google Chrome tabs and shared-profile `web-to-app` windows (YouTube Music, Google Keep, Flights, etc.) with zero open TCP ports:
1. Run `./scripts/install.sh` (or `uv run ubuntu-gemini-app install-chrome-bridge`) to install the Chrome Native Messaging host manifest (`~/.config/google-chrome/NativeMessagingHosts/io.github.orhunakkan.ubuntu_gemini_bridge.json`).
2. Open `chrome://extensions` in Google Chrome and enable **Developer mode**.
3. Click **Load unpacked** and select this repository's `chrome-extension/` folder. Verify the extension badge shows **ON** or run:
   ```bash
   ubuntu-gemini-app browser-status --tabs
   ```
   *(Note: `chrome-extension/manifest.json` includes a public-only RSA key so Chrome assigns a deterministic unpacked extension ID `kdafaigknfjaflocfmlmebifjgggmmbk` with no private key stored anywhere. You can also pass `--extension-id <id>` to `./scripts/install.sh` or `install-chrome-bridge` if you use a custom ID. After pulling repository updates to `chrome-extension/`, click **Reload** on the extension in `chrome://extensions`—or restart Chrome / reboot—so Chrome picks up new bridge methods such as `capture_tab`.)*

### GNOME Wayland Window & Workspace Control (`window-calls`)
Full window listing, focusing, minimizing, and moving across workspaces on GNOME Wayland uses the lightweight [Window Calls](https://extensions.gnome.org/extension/4724/window-calls/) GNOME Shell extension (`window-calls@domandoman.xyz`), with automatic fallback to `wmctrl` on X11 sessions and graceful degradation if unavailable. Check status and print setup steps anytime with:
```bash
uv run ubuntu-gemini-app setup-window-control
```
To install and enable it directly from the terminal (works on GNOME Shell 40–51, no `sudo` required):
```bash
SHELL_VER="$(gnome-shell --version | awk '{print int($3)}')"
DL_PATH="$(curl -fsSL "https://extensions.gnome.org/extension-info/?uuid=window-calls@domandoman.xyz&shell_version=${SHELL_VER}" \
  | python3 -c 'import sys, json; print(json.load(sys.stdin)["download_url"])')"
curl -fsSL "https://extensions.gnome.org${DL_PATH}" -o /tmp/window-calls.zip
gnome-extensions install --force /tmp/window-calls.zip && rm -f /tmp/window-calls.zip
gnome-extensions enable window-calls@domandoman.xyz 2>/dev/null || python3 -c '
import ast, subprocess
raw = subprocess.check_output(["gsettings", "get", "org.gnome.shell", "enabled-extensions"], text=True).strip()
exts = [] if raw.startswith("@as") else list(ast.literal_eval(raw))
if "window-calls@domandoman.xyz" not in exts:
    exts.append("window-calls@domandoman.xyz")
    subprocess.run(["gsettings", "set", "org.gnome.shell", "enabled-extensions", str(exts)], check=True)
'
```
*(On GNOME Wayland, GNOME Shell scans newly installed extensions at session start—log out and back in, or reboot, to activate `window-calls`, then verify with `ubuntu-gemini-app setup-window-control`. Once enabled, it persists across reboots.)*

### GNOME Global Keyboard Shortcuts
Run:
```bash
uv run ubuntu-gemini-app setup-hotkey
```
In *Settings → Keyboard → View and Customize Shortcuts → Custom Shortcuts*, add:
- **Talk / Interrupt (`Super+G` or `Super+Space`):** `~/.local/bin/ubuntu-gemini-app trigger` *(or `uv run --project <repo> ubuntu-gemini-app trigger`)*
- **Push-to-Talk Toggle (`Super+Shift+Space`):** `~/.local/bin/ubuntu-gemini-app ptt toggle`
- **Voice Dictation — Polish & Paste (`Super+Shift+D`):** `~/.local/bin/ubuntu-gemini-app dictate`
- **Continue Last Chat (`Super+Shift+C`, optional):** `~/.local/bin/ubuntu-gemini-app continue`

Or bind all four shortcuts at once from the terminal (after running `./scripts/install.sh` so `~/.local/bin/ubuntu-gemini-app` exists; appends safely to any existing custom shortcuts and takes effect immediately):
```bash
python3 - <<'PY'
import ast, os, subprocess
bin_path = os.path.expanduser("~/.local/bin/ubuntu-gemini-app")
base = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings"
schema = "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding"
shortcuts = [
    ("gemini-trigger", "Gemini Voice: Talk / Interrupt", f"{bin_path} trigger", "<Super>g"),
    ("gemini-ptt", "Gemini Voice: Push-to-Talk Toggle", f"{bin_path} ptt toggle", "<Super><Shift>space"),
    ("gemini-dictate", "Gemini Voice: Voice Dictation", f"{bin_path} dictate", "<Super><Shift>d"),
    ("gemini-continue", "Gemini Voice: Continue Last Chat", f"{bin_path} continue", "<Super><Shift>c"),
]
raw = subprocess.check_output(
    ["gsettings", "get", "org.gnome.settings-daemon.plugins.media-keys", "custom-keybindings"],
    text=True,
).strip()
existing = [] if raw.startswith("@as") else list(ast.literal_eval(raw))
for slug, name, cmd, binding in shortcuts:
    path = f"{base}/{slug}/"
    if path not in existing:
        existing.append(path)
    subprocess.run(["gsettings", "set", f"{schema}:{path}", "name", name], check=True)
    subprocess.run(["gsettings", "set", f"{schema}:{path}", "command", cmd], check=True)
    subprocess.run(["gsettings", "set", f"{schema}:{path}", "binding", binding], check=True)
subprocess.run(
    ["gsettings", "set", "org.gnome.settings-daemon.plugins.media-keys", "custom-keybindings", str(existing)],
    check=True,
)
PY
```

> **Push-to-Talk modes:** GNOME Custom Shortcuts fire on key-press only, so bind `ubuntu-gemini-app ptt toggle` (first press starts recording via Gemini Live `activity_start`, second press sends `activity_end` and lets Gemini answer). For true hold-to-talk, use the `PTT` button on the GTK4 pill (`UI_MODE=pill`) or bind key-down / key-up in `keyd` / `xremap` to `ubuntu-gemini-app ptt press` and `ubuntu-gemini-app ptt release`. Set `ACTIVATION_MODE=push_to_talk` in Preferences (or `.env`) to disable local wake-word scanning completely.

### Google Workspace (Gmail, Calendar, Drive, Docs, Tasks)
1. In [Google Cloud Console](https://console.cloud.google.com/), enable the **Gmail**, **Google Calendar**, **Google Drive**, **Google Docs**, and **Google Tasks** APIs.
2. Configure the OAuth consent screen (**External**, add your email under **Test users**).
3. Create an **OAuth 2.0 Client ID** of type **Desktop app**, download the JSON, and save it with `0600` permissions:
   ```bash
   mkdir -p ~/.config/ubuntu-gemini-app && chmod 700 ~/.config/ubuntu-gemini-app
   mv ~/Downloads/client_secret_*.json ~/.config/ubuntu-gemini-app/google_oauth_client.json
   chmod 600 ~/.config/ubuntu-gemini-app/google_oauth_client.json
   ```
4. Sign in via browser (stores the refresh token in GNOME Keyring, with a `0600` file fallback):
   ```bash
   uv run ubuntu-gemini-app auth-google
   ```

### Optional Local MCP Servers & Custom Voice Routines
Use `~/.config/ubuntu-gemini-app/config.toml` to configure local stdio MCP servers and custom multi-step voice routines (macros) side by side:
```toml
[mcp_servers.example]
command = "npx"
args = ["-y", "@example/some-mcp-server"]
risk_tier = "CONFIRM_REQUIRED"

[routines.coding_setup]
name = "Coding Setup"
description = "Enable dark mode, turn on Do Not Disturb, and open VS Code."
triggers = ["coding setup", "time to code"]
speak_summary = "Coding setup is ready."

[[routines.coding_setup.steps]]
tool = "set_dark_mode"
args = { enabled = true }

[[routines.coding_setup.steps]]
tool = "set_do_not_disturb"
args = { enabled = true }

[[routines.coding_setup.steps]]
tool = "open_app"
args = { name = "Visual Studio Code" }
```

Three built-in routines are always available (and can be overridden by defining the same slug in `config.toml`):
- **`focus_mode`** (*"focus mode"*, *"deep work"*): Pauses media (`media_control`), enables GNOME Do Not Disturb (`set_do_not_disturb`), and starts a 45-minute Focus Session timer (`set_timer`).
- **`morning_briefing`** (*"morning briefing"*, *"start my day"*): Checks upcoming Google Calendar events (`calendar_list_events`), unread Gmail messages (`gmail_search`), and open Google Tasks (`tasks_list`).
- **`end_of_day`** (*"end of day"*, *"wrap up"*): Lists running apps (`list_running_apps`), pending tasks (`tasks_list`), and active timers (`list_timers`).

### Proactive Spoken Reminders, Timers & Meeting Heads-Up
- **Persistent Reminders:** Ask Gemini *"Remind me in 20 minutes to check the oven"* or *"Remind me at 3:30 PM to call Alex"* (or run `ubuntu-gemini-app reminders add "..." --in-minutes 20`). Reminders are stored atomically with `0600` permissions in `~/.local/share/ubuntu-gemini-app/reminders.json` and survive daemon restarts.
- **Zero-Cost Spoken Alerts:** When a timer finishes, a reminder is due, or a Google Calendar meeting is starting within `CALENDAR_ALERT_LEAD_MINUTES` (default `5` minutes), the daemon always sends a `notify-send` notification. If a Live session is active, it injects `[System Alert]` into the ongoing conversation; when idle and unmuted (and GNOME Do Not Disturb is off when `PROACTIVE_RESPECT_DND=true`), it plays a gentle reminder chime and opens a short-lived `gemini-4-live` turn to speak the alert before closing immediately.

## CLI Commands

| Command | Description |
| :--- | :--- |
| `uv run ubuntu-gemini-app run` | Start daemon (wake word + IPC + GTK4 floating pill). Flags: `--no-wake-word`, `--no-ui` |
| `uv run ubuntu-gemini-app trigger` | Wake the running daemon immediately (for GNOME hotkeys) |
| `uv run ubuntu-gemini-app ptt {press,release,toggle}` | Push-to-Talk manual speech control (`activity_start` / `activity_end`) |
| `uv run ubuntu-gemini-app preferences` | Launch the GTK4 + Libadwaita Preferences Window |
| `uv run ubuntu-gemini-app audit [--limit 50] [--tool <name>] [--tier <tier>] [--json]` | Inspect the redacted structured tool invocation audit log |
| `uv run ubuntu-gemini-app usage [--days 30] [--json]` | Show Gemini Live API session minutes and token usage summary |
| `uv run ubuntu-gemini-app continue [--session <id>]` | Wake the daemon and inject recent turns from the last (or chosen) conversation |
| `uv run ubuntu-gemini-app dictate` | Toggle Voice Dictation ("Polish & Paste") on the daemon, or run standalone one-shot dictation |
| `uv run ubuntu-gemini-app history [--limit 10] [--session <id>] [--clear]` | List recent transcripts, inspect a session's turns, or clear saved history |
| `uv run ubuntu-gemini-app stop` | End the active conversation or dictation and return to standby |
| `uv run ubuntu-gemini-app mute` / `unmute` | Mute or unmute microphone capture |
| `uv run ubuntu-gemini-app status` | Print current daemon state as JSON |
| `uv run ubuntu-gemini-app chat` | Run a single immediate session (`--text "..."` optional) |
| `uv run ubuntu-gemini-app check` | Verify API key, PipeWire AEC, tools, and Workspace auth |
| `uv run ubuntu-gemini-app setup-aec` | Write PipeWire WebRTC echo-cancellation config |
| `uv run ubuntu-gemini-app setup-hotkey` | Print GNOME shortcut setup instructions |
| `uv run ubuntu-gemini-app setup-window-control` | Probe GNOME Wayland `window-calls` D-Bus status and print setup steps |
| `uv run ubuntu-gemini-app auth-google` | Run interactive Google Workspace OAuth2 sign-in |
| `uv run ubuntu-gemini-app install-chrome-bridge` | Install Chrome Native Messaging host manifest for `chrome-extension/` |
| `uv run ubuntu-gemini-app browser-status` | Check Chrome Extension Bridge connection (`--tabs` lists open Chrome/WebToApp tabs) |
| `uv run ubuntu-gemini-app memory list [--category ...]` | List saved personal memories (optionally filtered by category) |
| `uv run ubuntu-gemini-app memory add <key> <value> [--category general]` | Save or update a personal memory in the local SQLite store |
| `uv run ubuntu-gemini-app memory delete <key>` | Delete a saved memory by key |
| `uv run ubuntu-gemini-app memory clear` | Remove all saved personal memories |
| `uv run ubuntu-gemini-app routines list` | List built-in and custom voice routines from `config.toml` |
| `uv run ubuntu-gemini-app routines run <slug>` | Execute a routine directly by slug or name |
| `uv run ubuntu-gemini-app reminders list` | List all pending persistent reminders |
| `uv run ubuntu-gemini-app reminders add <message> --in-minutes <N>` | Schedule a persistent reminder (`--at-iso` also supported) |
| `uv run ubuntu-gemini-app reminders cancel [id]` | Cancel a pending reminder by ID (or latest if omitted) |

## Preferences, Runtime Switching, Tool Audit Log & Usage Meter

- **GTK4 + Libadwaita Preferences Window:** Open **Preferences…** from the Ubuntu Top Bar menu or run `uv run ubuntu-gemini-app preferences`. Changes are validated and atomically written to `~/.config/ubuntu-gemini-app/preferences.toml` (`0600` permissions) with strict precedence `defaults < .env < preferences.toml < process env vars`—`.env` and `GEMINI_API_KEY` are never touched.
  - **Voice & Model:** Switch model, choose from 24 curated Gemini 4 Live preset voices (or type any custom voice from the 2,000+ catalog), pick thinking level (`minimal` / `low` / `medium` / `high`), and tune inactivity timeout.
  - **Audio & Activation:** Pick `hybrid`, `wake_word`, or `push_to_talk` mode, tune wake-word model/sensitivity, switch echo protection (`auto` / `half_duplex` / `off`), and adjust barge-in RMS threshold.
  - **Safety & Files:** Adjust `SafetyGate` confirmation TTL, manage `ALLOWED_DIRS`, and select browser backend.
  - **MCP & Usage:** Inspect configured MCP servers (with an **Open config.toml** button), view live Today / 30-Day Live API usage, and browse recent redacted tool audit entries.
- **Runtime Voice Commands:** Say *"Switch to Puck voice"*, *"Set thinking level to medium"*, or *"Turn off echo protection"*. Echo protection takes effect immediately inside the active audio loop; voice and thinking switches persist immediately and can cleanly reconnect after the current turn completes while preserving session context via session resumption.
- **Tool Audit Log & Usage Meter:** Inspect redacted tool calls anytime with `ubuntu-gemini-app audit --limit 50 --tier CONFIRM_REQUIRED` (or `--json`), and view Today / 30-day session minutes and prompt/cached/response/thought token counts with `ubuntu-gemini-app usage --days 30` (or `--json`).

## Companion Window, Visual Confirmation & Voice Dictation

- **Companion Activity Window:** Click **Open Activity & Captions** in the Ubuntu Top Bar menu to open the single-instance GTK4 + Libadwaita window with:
  - **Live Tab:** Real-time `You:` and `Gemini:` caption bubbles, one-click **Copy Last Response**, and clickable **Open** / **Copy** action chips for URLs, backtick code snippets, and local home paths.
  - **Visual SafetyGate Banner:** Whenever a `CONFIRM_REQUIRED` action is staged (and `AUTO_SHOW_CONFIRM_CARD=true`), the Companion Window automatically pops up with an orange **Confirm Action** banner and **Approve** / **Cancel** buttons (also mirrored in the Top Bar menu). Clicking Approve or Cancel executes/cancels immediately over IPC and notifies the active `gemini-4-live` session so Gemini acknowledges it naturally without re-asking.
  - **History Tab:** Browse past sessions saved in `~/.local/share/ubuntu-gemini-app/history.db`, inspect turns, and click **Continue This Chat** to resume with context injected via `send_client_content`.
- **Voice Dictation ("Polish & Paste"):** Press your `Super+Shift+D` shortcut (or click **Dictate Text** in the Top Bar / **Dictate** in the Companion Window) to stream 16 kHz audio to `gemini-transcribe-live-1` (`SMART` mode removes filler words and adds clean punctuation). Press the shortcut again or pause for `DICTATION_SILENCE_TIMEOUT_SECONDS` (default `6.0`s) to finalize; text is copied to your Wayland clipboard (`wl-copy`) with a desktop notification (*"Dictation copied — press Ctrl+V"*). Set `DICTATION_DELIVERY=type` to try typing via `ydotool` / `wtype` with automatic clipboard fallback.

## Vision, Screen Sharing & Smart Audio

- **Ask about your screen or active tab:** Say *"What's this error on my screen?"* (uses `capture_screen`) or *"Summarize the chart in my Chrome tab"* (uses `capture_browser_tab`). Screenshots are resized to `VISION_MAX_WIDTH` (default `1280` px) JPEG quality `75` and streamed directly to `gemini-4-live`.
- **Continuous screen sharing:** Say *"Share my screen"* (`toggle_screen_share`) or click **Share Screen** / **Stop Screen Share** in the Ubuntu Top Bar menu to stream periodic frames (`SCREEN_SHARE_FPS`, default `1.0` FPS). Screen sharing stops automatically when the conversation ends.
- **Smart PipeWire Audio:** When `AUTO_DETECT_HEADPHONES=true` and `ECHO_PROTECTION=auto`, wired headphones and Bluetooth headsets automatically switch the session to full-duplex (`off`) while laptop speakers keep PipeWire AEC + RMS gating. Background apps (Spotify, Chrome, etc.) are automatically ducked to `DUCK_VOLUME_PERCENT` (`20%`)—or paused via MPRIS when `AUTO_DUCK_MEDIA=pause`—and restored cleanly when the session ends.

## Key Environment Variables (`.env`)

See [`.env.example`](.env.example) for the complete list:

- `GEMINI_API_KEY` — Required Gemini Developer API key.
- `GEMINI_LIVE_MODEL` — Default `gemini-4-live`.
- `GEMINI_LIVE_VOICE` — Prebuilt voice name (default `Kore`).
- `GEMINI_THINKING_LEVEL` — `minimal` (fast default), `low`, `medium`, or `high`.
- `ENABLE_GOOGLE_SEARCH` — Enable built-in Google Search grounding in Live sessions (default `true`).
- `ENABLE_VISION` — Enable `capture_screen`, `capture_browser_tab`, and `toggle_screen_share` tools (default `true`).
- `ENABLE_PROACTIVE_VIDEO` — Allow Gemini to comment proactively on visual changes during screen sharing (default `false`).
- `VISION_MAX_WIDTH` — Max screenshot width in pixels before JPEG streaming (`320`–`2560`, default `1280`).
- `SCREEN_SHARE_FPS` — Frame rate for continuous screen sharing (`0.2`–`2.0`, default `1.0`).
- `MEMORY_DB_PATH` — Local SQLite database path for personal memory (default `~/.local/share/ubuntu-gemini-app/memory.db`, `0600` permissions).
- `HISTORY_DB_PATH` — Local SQLite database path for conversation transcripts (default `~/.local/share/ubuntu-gemini-app/history.db`, `0600` permissions).
- `HISTORY_MAX_SESSIONS` — Maximum number of saved conversation sessions before oldest are pruned (default `100`).
- `AUTO_SHOW_CONFIRM_CARD` — Automatically open/focus the Companion Window when a `CONFIRM_REQUIRED` action is staged (default `true`).
- `DICTATION_MODEL` — Live transcription model for Voice Dictation (default `gemini-transcribe-live-1`).
- `DICTATION_MODE` — `SMART` (filler removal & formatting, default) or `VERBATIM`.
- `DICTATION_DELIVERY` — `clipboard` (`wl-copy` + desktop notification, default on GNOME Wayland) or `type` (`ydotool` / `wtype` with clipboard fallback).
- `DICTATION_CUSTOM_VOCABULARY` — Optional comma-separated vocabulary terms (up to 1,000) for dictation.
- `DICTATION_SILENCE_TIMEOUT_SECONDS` — Auto-finalize dictation after silence following speech (default `6.0` s).
- `ACTIVATION_MODE` — `hybrid` (wake word + PTT shortcuts, default), `wake_word`, or `push_to_talk` (disables local wake-word scanning completely).
- `WAKE_WORD_MODEL` — Default `hey_jarvis` (or path to a custom `.onnx` model).
- `PREFERENCES_PATH` — Path to non-secret runtime user preferences TOML (default `~/.config/ubuntu-gemini-app/preferences.toml`, `0600` permissions).
- `AUDIT_DB_PATH` — Local SQLite database path for redacted tool audit logs (default `~/.local/share/ubuntu-gemini-app/audit.db`, `0600` permissions).
- `USAGE_DB_PATH` — Local SQLite database path for Live API session duration and token usage (default `~/.local/share/ubuntu-gemini-app/usage.db`, `0600` permissions).
- `ECHO_PROTECTION` — `auto` (PipeWire AEC + RMS barge-in gate for speakers), `half_duplex` (strict mic mute while speaking), or `off` (full-duplex for headphones).
- `AUTO_DETECT_HEADPHONES` — Automatically use full-duplex (`off`) when headphones/Bluetooth headsets are active and `ECHO_PROTECTION=auto` (default `true`).
- `AUTO_DUCK_MEDIA` — `duck` (lower non-agent PipeWire streams, default), `pause` (pause active MPRIS players), or `off`.
- `DUCK_VOLUME_PERCENT` — Target volume percentage (`0`–`100`, default `20`) when `AUTO_DUCK_MEDIA=duck`.
- `UI_MODE` — `topbar` (Ubuntu Top Bar indicator, default, no Dock window) or `pill` (floating GTK4 pill).
- `BROWSER_BACKEND` — `auto` (live Chrome Extension Bridge, default — never spawns an isolated Chrome window), `extension` (strictly extension bridge), or `cdp` (isolated Playwright/CDP Chrome profile).
- `ALLOWED_DIRS` — Colon-separated directories accessible to file tools (default `~/Documents:~/Downloads:~/Desktop`).
- `REMINDERS_PATH` — JSON file path for persistent reminders (default `~/.local/share/ubuntu-gemini-app/reminders.json`, `0600` permissions).
- `PROACTIVE_SPOKEN_ALERTS` — Speak finished timers, due reminders, and meeting heads-ups via a short-lived Live turn when idle (default `true`).
- `PROACTIVE_RESPECT_DND` — Skip spoken audio and send desktop notification only when GNOME Do Not Disturb is active (default `true`).
- `PROACTIVE_CALENDAR_ALERTS` — Poll Google Calendar in the background for upcoming meeting heads-ups when Workspace OAuth is signed in (default `true`).
- `CALENDAR_ALERT_LEAD_MINUTES` — Announce meetings starting within this many minutes (`1`–`60`, default `5`).
- `CALENDAR_POLL_INTERVAL_SECONDS` — Background Google Calendar poll interval in seconds (`15`–`900`, default `120`).

## Running Tests

```bash
uv run pytest -v
```

## Security & Privacy Notes

- Never commit `.env` or OAuth JSON/token files (all are excluded in [`.gitignore`](.gitignore)).
- Local file tools strictly resolve symlinks and reject any path outside `ALLOWED_DIRS`.
- The Chrome Extension Bridge communicates strictly via Chrome Native Messaging (authenticated by extension ID) and a user-only `0600` Unix domain socket in `$XDG_RUNTIME_DIR` — no TCP port is opened, password input values are never read, and high-impact clicks/submissions/JS evaluations require spoken confirmation.
- Local personal memory (`memory.db`), conversation transcripts (`history.db`), redacted tool audit logs (`audit.db`), session usage metrics (`usage.db`), and non-secret preferences (`preferences.toml`) are stored solely on disk with strict `0700` directory and `0600` file permissions. Sensitive argument keys (`password`, `passwd`, `secret`, `token`, `api_key`, `authorization`, `cookie`, `credential`) are automatically redacted before writing to `audit.db`, and `GEMINI_API_KEY` is never accepted or stored by `preferences.toml` or IPC `update_settings`.
- Google OAuth refresh tokens are stored in GNOME Keyring (Secret Service) with a `0600` fallback file.
