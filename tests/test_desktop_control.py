"""Offline unit tests for Issue #3: Audio devices, GNOME focus/power/battery, windows/workspaces, and XDG Trash."""

from __future__ import annotations

import json
from pathlib import Path
import shutil

import pytest

from ubuntu_gemini_app.config import Settings
from ubuntu_gemini_app.live.prompt import build_system_prompt
from ubuntu_gemini_app.main import build_default_registry, cli
from ubuntu_gemini_app.tools.files import LocalFilesPlugin, ScopedFileManager
from ubuntu_gemini_app.tools.registry import ToolRegistry
from ubuntu_gemini_app.tools.system import (
    CommandResult,
    UbuntuSystemController,
    UbuntuSystemPlugin,
)
from ubuntu_gemini_app.tools.windows import WindowControlPlugin, WindowManagerController


# ---------------------------------------------------------------------------
# Part 1: PipeWire Audio Device Switching
# ---------------------------------------------------------------------------


def test_audio_devices_pactl_json_filters_monitors_and_fuzzy_switches() -> None:
    calls: list[list[str]] = []
    sinks_json = json.dumps(
        [
            {
                "index": 42,
                "name": "alsa_output.pci-0000_00_1f.3.analog-stereo",
                "description": "Built-in Audio Analog Stereo",
                "active_port": "analog-output-speaker",
            },
            {
                "index": 58,
                "name": "bluez_output.AA_BB_CC_DD.a2dp-sink",
                "description": "Sony WH-1000XM5",
                "active_port": "headset-output",
            },
        ]
    )
    sources_json = json.dumps(
        [
            {
                "index": 43,
                "name": "alsa_output.pci-0000_00_1f.3.analog-stereo.monitor",
                "description": "Monitor of Built-in Audio Analog Stereo",
                "monitor_source": "alsa_output.pci-0000_00_1f.3.analog-stereo",
                "active_port": "",
            },
            {
                "index": 74,
                "name": "alsa_input.usb-Logitech_Yeti_Orb-00.mono-fallback",
                "description": "Yeti Orb Mono",
                "monitor_source": "",
                "active_port": "analog-input-mic",
            },
        ]
    )

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        calls.append(argv)
        if argv == ["pactl", "get-default-sink"]:
            return CommandResult(0, "alsa_output.pci-0000_00_1f.3.analog-stereo", "")
        if argv == ["pactl", "get-default-source"]:
            return CommandResult(0, "alsa_input.usb-Logitech_Yeti_Orb-00.mono-fallback", "")
        if argv == ["pactl", "--format=json", "list", "sinks"]:
            return CommandResult(0, sinks_json, "")
        if argv == ["pactl", "--format=json", "list", "sources"]:
            return CommandResult(0, sources_json, "")
        if argv[:2] == ["pactl", "set-default-sink"]:
            return CommandResult(0, "", "")
        if argv[:2] == ["pactl", "set-default-source"]:
            return CommandResult(0, "", "")
        return CommandResult(1, "", f"unexpected: {argv}")

    ctrl = UbuntuSystemController(runner=fake_runner)
    listed = ctrl.list_audio_devices("all")
    assert listed["status"] == "ok"
    assert len(listed["outputs"]) == 2
    assert listed["outputs"][0]["is_default"] is True
    assert listed["outputs"][1]["description"] == "Sony WH-1000XM5"
    # Loopback .monitor source MUST be excluded
    assert len(listed["inputs"]) == 1
    assert listed["inputs"][0]["description"] == "Yeti Orb Mono"
    assert listed["inputs"][0]["is_default"] is True

    # Fuzzy match "sony headphones" -> "Sony WH-1000XM5"
    switched = ctrl.set_audio_device("sony headphones", device_type="output")
    assert switched["status"] == "ok"
    assert switched["device_type"] == "output"
    assert switched["selected"]["description"] == "Sony WH-1000XM5"
    assert ["pactl", "set-default-sink", "bluez_output.AA_BB_CC_DD.a2dp-sink"] in calls

    # Input mic switching
    mic_switched = ctrl.set_audio_device("yeti", device_type="input")
    assert mic_switched["status"] == "ok"
    assert ["pactl", "set-default-source", "alsa_input.usb-Logitech_Yeti_Orb-00.mono-fallback"] in calls

    # Unknown device returns not_found with available candidates
    missing = ctrl.set_audio_device("nonexistent quantum speaker", device_type="output")
    assert missing["status"] == "not_found"
    assert len(missing["available"]) == 2


def test_audio_devices_wpctl_status_fallback() -> None:
    calls: list[list[str]] = []
    wpctl_output = """PipeWire 'pipewire-0' [1.6.2, user@ubuntu]
Audio
 ├─ Devices:
 │      55. Built-in Audio                     [alsa]
 │
 ├─ Sinks:
 │      68. HDMI Output Stereo                 [vol: 0.40]
 │  *   69. CalDigit TS4 Audio Analog Stereo   [vol: 0.46]
 │
 ├─ Sources:
 │      71. StreamCam Analog Stereo            [vol: 1.00]
 │  *   74. Yeti Orb Mono                      [vol: 1.00]
 │
 └─ Filters:
        36. echo_cancel_source                 [Audio/Source]
Video
 └─ Devices:
"""

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        calls.append(argv)
        if argv[0] == "pactl":
            return CommandResult(1, "", "pactl json unsupported")
        if argv == ["wpctl", "status"]:
            return CommandResult(0, wpctl_output, "")
        if argv[:2] == ["wpctl", "set-default"]:
            return CommandResult(0, "", "")
        return CommandResult(1, "", f"unexpected: {argv}")

    ctrl = UbuntuSystemController(runner=fake_runner)
    listed = ctrl.list_audio_devices("all")
    assert listed["status"] == "ok"
    assert len(listed["outputs"]) == 2
    assert listed["outputs"][0]["id"] == 68
    assert listed["outputs"][0]["is_default"] is False
    assert listed["outputs"][1]["id"] == 69
    assert listed["outputs"][1]["is_default"] is True
    assert len(listed["inputs"]) == 2
    assert listed["inputs"][1]["id"] == 74
    assert listed["inputs"][1]["is_default"] is True

    # Switching falls back to `wpctl set-default <id>`
    switched = ctrl.set_audio_device("HDMI", device_type="output")
    assert switched["status"] == "ok"
    assert switched["selected"]["id"] == 68
    assert ["wpctl", "set-default", "68"] in calls


# ---------------------------------------------------------------------------
# Part 2: GNOME Focus, Night Light, Power Profiles, Battery & Session Power
# ---------------------------------------------------------------------------


def test_do_not_disturb_inverted_semantics_and_night_light_clamping() -> None:
    gsettings_state: dict[tuple[str, str], str] = {
        ("org.gnome.desktop.notifications", "show-banners"): "true",
    }
    calls: list[list[str]] = []

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        calls.append(argv)
        if argv[:2] == ["gsettings", "get"] and len(argv) == 4:
            val = gsettings_state.get((argv[2], argv[3]), "false")
            return CommandResult(0, val, "")
        if argv[:2] == ["gsettings", "set"] and len(argv) == 5:
            gsettings_state[(argv[2], argv[3])] = argv[4]
            return CommandResult(0, "", "")
        return CommandResult(1, "", "bad cmd")

    ctrl = UbuntuSystemController(runner=fake_runner)

    # show-banners=true => DND is False
    assert ctrl.get_do_not_disturb() == {
        "status": "ok",
        "do_not_disturb": False,
        "show_banners": True,
    }

    # Enabling DND sets show-banners=false
    res_on = ctrl.set_do_not_disturb(True)
    assert res_on == {"status": "ok", "do_not_disturb": True, "show_banners": False}
    assert gsettings_state[("org.gnome.desktop.notifications", "show-banners")] == "false"
    assert ctrl.get_do_not_disturb()["do_not_disturb"] is True

    # Disabling DND sets show-banners=true
    res_off = ctrl.set_do_not_disturb(False)
    assert res_off == {"status": "ok", "do_not_disturb": False, "show_banners": True}
    assert gsettings_state[("org.gnome.desktop.notifications", "show-banners")] == "true"

    # Night Light clamping (1700..6500K)
    nl_low = ctrl.set_night_light(True, temperature=900)
    assert nl_low == {"status": "ok", "night_light_enabled": True, "temperature": 1700}
    assert gsettings_state[("org.gnome.settings-daemon.plugins.color", "night-light-temperature")] == "1700"

    nl_high = ctrl.set_night_light(True, temperature=12000)
    assert nl_high == {"status": "ok", "night_light_enabled": True, "temperature": 6500}
    assert gsettings_state[("org.gnome.settings-daemon.plugins.color", "night-light-temperature")] == "6500"

    nl_off = ctrl.set_night_light(False)
    assert nl_off == {"status": "ok", "night_light_enabled": False}


def test_power_status_upower_sysfs_and_desktop_no_battery(tmp_path: Path) -> None:
    profiles_list = """* balanced:
    CpuDriver: intel_pstate

  performance:
    CpuDriver: intel_pstate

  power-saver:
    CpuDriver: intel_pstate
"""

    # 1) UPower D-Bus present battery
    upower_present = (
        "({'IsPresent': <true>, 'Percentage': <82.5>, 'State': <uint32 2>, "
        "'TimeToEmpty': <int64 7200>, 'TimeToFull': <int64 0>},)"
    )

    def runner_upower(argv: list[str], stdin_text: str | None) -> CommandResult:
        if argv == ["powerprofilesctl", "get"]:
            return CommandResult(0, "balanced", "")
        if argv == ["powerprofilesctl", "list"]:
            return CommandResult(0, profiles_list, "")
        if argv[0] == "gdbus" and "org.freedesktop.UPower" in argv:
            return CommandResult(0, upower_present, "")
        return CommandResult(1, "", "unhandled")

    ctrl1 = UbuntuSystemController(runner=runner_upower, power_supply_dir=tmp_path)
    st1 = ctrl1.get_power_status()
    assert st1["status"] == "ok"
    assert st1["power_profile"] == "balanced"
    assert st1["available_profiles"] == ["balanced", "performance", "power-saver"]
    assert st1["has_battery"] is True
    assert st1["battery"]["percentage"] == 82.5
    assert st1["battery"]["state"] == "discharging"
    assert st1["battery"]["time_to_empty_seconds"] == 7200
    assert st1["battery"]["source"] == "upower"

    # 2) UPower fails -> /sys/class/power_supply fallback
    bat0 = tmp_path / "BAT0"
    bat0.mkdir()
    (bat0 / "capacity").write_text("64\n", encoding="utf-8")
    (bat0 / "status").write_text("Charging\n", encoding="utf-8")

    def runner_sysfs(argv: list[str], stdin_text: str | None) -> CommandResult:
        if argv == ["powerprofilesctl", "get"]:
            return CommandResult(0, "power-saver", "")
        if argv == ["powerprofilesctl", "list"]:
            return CommandResult(0, profiles_list, "")
        return CommandResult(1, "", "dbus unavailable")

    ctrl2 = UbuntuSystemController(runner=runner_sysfs, power_supply_dir=tmp_path)
    st2 = ctrl2.get_power_status()
    assert st2["has_battery"] is True
    assert st2["battery"]["percentage"] == 64.0
    assert st2["battery"]["state"] == "charging"
    assert st2["battery"]["source"] == "sysfs"

    # 3) Desktop without battery (UPower IsPresent=false)
    upower_absent = "({'IsPresent': <false>, 'Percentage': <0.0>, 'State': <uint32 0>},)"

    def runner_desktop(argv: list[str], stdin_text: str | None) -> CommandResult:
        if argv == ["powerprofilesctl", "get"]:
            return CommandResult(0, "performance", "")
        if argv == ["powerprofilesctl", "list"]:
            return CommandResult(0, profiles_list, "")
        if argv[0] == "gdbus" and "org.freedesktop.UPower" in argv:
            return CommandResult(0, upower_absent, "")
        return CommandResult(1, "", "unhandled")

    ctrl3 = UbuntuSystemController(runner=runner_desktop, power_supply_dir=tmp_path)
    st3 = ctrl3.get_power_status()
    assert st3["has_battery"] is False
    assert st3["battery"] is None


async def test_power_profile_lock_screen_and_confirm_gated_power_action() -> None:
    calls: list[list[str]] = []

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        calls.append(argv)
        if argv[:2] == ["powerprofilesctl", "set"]:
            return CommandResult(0, "", "")
        if argv[0] == "gdbus" and "org.gnome.ScreenSaver" in argv:
            return CommandResult(0, "()", "")
        if argv[0] == "systemctl":
            return CommandResult(0, "", "")
        return CommandResult(1, "", "unhandled")

    ctrl = UbuntuSystemController(runner=fake_runner)
    reg = ToolRegistry()
    reg.register_plugin(UbuntuSystemPlugin(ctrl))

    # Power profile normalization ("power saver" -> "power-saver")
    prof = await reg.dispatch("set_power_profile", {"profile": "power saver"})
    assert prof == {"status": "ok", "power_profile": "power-saver"}
    assert ["powerprofilesctl", "set", "power-saver"] in calls

    # lock_screen is SAFE_MUTATE -> executes immediately
    locked = await reg.dispatch("lock_screen", {})
    assert locked["status"] == "ok"
    assert locked["locked"] is True

    # system_power_action is CONFIRM_REQUIRED -> staged via SafetyGate first
    staged = await reg.dispatch("system_power_action", {"action": "suspend"})
    assert staged["status"] == "confirmation_required"
    assert "suspend" in staged["summary"].lower()
    assert not any(c[0] == "systemctl" for c in calls)

    # Confirm executes systemctl suspend
    confirmed = await reg.dispatch("confirm_pending_action", {"token": staged["token"]})
    assert confirmed["status"] == "executed"
    assert confirmed["result"] == {"status": "ok", "action": "suspend"}
    assert ["systemctl", "suspend"] in calls


# ---------------------------------------------------------------------------
# Part 3: Window & Workspace Management
# ---------------------------------------------------------------------------


async def test_window_manager_gnome_window_calls_backend() -> None:
    calls: list[list[str]] = []
    windows_payload = json.dumps(
        [
            {
                "id": 101,
                "title": "main.py - Visual Studio Code",
                "wm_class": "Code",
                "workspace": 0,
                "focus": True,
                "in_current_workspace": True,
            },
            {
                "id": 202,
                "title": "Spotify Premium",
                "wm_class": "Spotify",
                "workspace": 1,
                "focus": False,
                "in_current_workspace": False,
            },
        ]
    )

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        calls.append(argv)
        if argv[0] == "gdbus" and any(a.endswith(".List") for a in argv):
            return CommandResult(0, f"({windows_payload!r},)", "")
        if argv[0] == "gdbus":
            return CommandResult(0, "()", "")
        if argv[:2] == ["gsettings", "get"] and argv[3] == "num-workspaces":
            return CommandResult(0, "4", "")
        if argv[:2] == ["gsettings", "get"] and argv[3] == "dynamic-workspaces":
            return CommandResult(0, "true", "")
        return CommandResult(1, "", f"unexpected: {argv}")

    ctrl = WindowManagerController(runner=fake_runner, session_type="wayland")
    reg = ToolRegistry()
    reg.register_plugin(WindowControlPlugin(ctrl))

    assert ctrl._detect_backend() == "gnome_window_calls"

    listed = await reg.dispatch("list_windows", {})
    assert listed["status"] == "ok"
    assert listed["backend"] == "gnome_window_calls"
    assert listed["count"] == 2

    focused = await reg.dispatch("focus_window", {"query": "Visual Studio Code"})
    assert focused["status"] == "ok"
    assert focused["window"]["id"] == 101
    assert any(a.endswith(".Activate") for c in calls for a in c)

    minimized = await reg.dispatch("minimize_window", {"query": "Spotify"})
    assert minimized["status"] == "ok"
    assert minimized["window"]["id"] == 202
    assert any(a.endswith(".Minimize") for c in calls for a in c)

    switched_num = await reg.dispatch("switch_workspace", {"workspace": "2"})
    assert switched_num["status"] == "ok"
    assert switched_num["workspace"] == 2
    assert switched_num["workspace_index"] == 1

    switched_next = await reg.dispatch("switch_workspace", {"workspace": "next"})
    assert switched_next["status"] == "ok"
    assert switched_next["workspace_index"] == 1

    moved = await reg.dispatch("move_window_to_workspace", {"query": "Spotify", "workspace": 3})
    assert moved["status"] == "ok"
    assert moved["workspace"] == 3
    assert moved["workspace_index"] == 2
    assert any(
        any(a.endswith(".MoveToWorkspace") for a in c) and c[-2:] == ["202", "2"]
        for c in calls
    )


def test_window_manager_x11_wmctrl_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/wmctrl" if name == "wmctrl" else None)

    wmctrl_lpx = (
        "0x04000003  0 1234  code.Code          ubuntu-pc  app.py - Visual Studio Code\n"
        "0x05000007  1 5678  Navigator.firefox  ubuntu-pc  Ubuntu Docs - Mozilla Firefox\n"
    )
    wmctrl_d = (
        "0  * DG: 1920x1080  VP: 0,0  WA: 0,0 1920x1080  Workspace 1\n"
        "1  - DG: 1920x1080  VP: 0,0  WA: 0,0 1920x1080  Workspace 2\n"
    )

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        calls.append(argv)
        if argv[0] == "gdbus":
            return CommandResult(1, "", "No such interface")
        if argv == ["wmctrl", "-lpx"]:
            return CommandResult(0, wmctrl_lpx, "")
        if argv == ["wmctrl", "-d"]:
            return CommandResult(0, wmctrl_d, "")
        if argv[0] == "wmctrl":
            return CommandResult(0, "", "")
        return CommandResult(1, "", f"unexpected: {argv}")

    ctrl = WindowManagerController(runner=fake_runner, session_type="x11")
    assert ctrl._detect_backend() == "wmctrl"

    listed = ctrl.list_windows()
    assert listed["status"] == "ok"
    assert listed["backend"] == "wmctrl"
    assert listed["count"] == 2
    assert listed["windows"][0]["in_current_workspace"] is True
    assert listed["windows"][1]["in_current_workspace"] is False

    assert ctrl.focus_window("Firefox")["status"] == "ok"
    assert ["wmctrl", "-ia", "0x05000007"] in calls

    assert ctrl.minimize_window("Visual Studio Code")["status"] == "ok"
    assert ["wmctrl", "-ir", "0x04000003", "-b", "add,hidden"] in calls

    sw = ctrl.switch_workspace("next")
    assert sw["status"] == "ok"
    assert sw["workspace"] == 2
    assert ["wmctrl", "-s", "1"] in calls

    mv = ctrl.move_window_to_workspace("Firefox", 1)
    assert mv["status"] == "ok"
    assert ["wmctrl", "-ir", "0x05000007", "-t", "0"] in calls


def test_window_manager_graceful_unsupported_wayland_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        if argv[:2] == ["gsettings", "get"] and argv[3] == "num-workspaces":
            return CommandResult(0, "2", "")
        if argv[:2] == ["gsettings", "get"] and argv[3] == "dynamic-workspaces":
            return CommandResult(0, "false", "")
        return CommandResult(1, "", "Object does not exist at path /org/gnome/Shell/Extensions/Windows")

    ctrl = WindowManagerController(runner=fake_runner, session_type="wayland")
    assert ctrl._detect_backend() == "none"

    ws_info = ctrl.get_workspace_info()
    assert ws_info["status"] == "ok"
    assert ws_info["num_workspaces"] == 2
    assert ws_info["dynamic_workspaces"] is False
    assert ws_info["backend"] == "none"

    listed = ctrl.list_windows()
    assert listed["status"] == "unsupported"
    assert "setup-window-control" in listed["error"]

    switched = ctrl.switch_workspace(2)
    assert switched["status"] == "unsupported"
    assert "setup-window-control" in switched["error"]


# ---------------------------------------------------------------------------
# Part 4: Safe File Deletion via XDG Trash & Undo
# ---------------------------------------------------------------------------


async def test_xdg_trash_default_delete_permanent_delete_and_scoped_restore(tmp_path: Path) -> None:
    docs = tmp_path / "Documents"
    outside = tmp_path / "Outside"
    docs.mkdir()
    outside.mkdir()

    draft = docs / "draft.txt"
    perm_file = docs / "temp.log"
    draft.write_text("hello draft", encoding="utf-8")
    perm_file.write_text("permanent delete me", encoding="utf-8")

    # Simulate an in-memory XDG Trash store (never touches host ~/.local/share/Trash)
    trash_store: dict[str, tuple[Path, str]] = {
        "trash:///secret.txt": (outside / "secret.txt", "top secret"),
    }
    trash_calls: list[list[str]] = []

    def fake_trash_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        trash_calls.append(argv)
        if argv[:2] == ["gio", "trash"] and len(argv) == 3 and not argv[2].startswith("--"):
            p = Path(argv[2])
            if not p.exists():
                return CommandResult(1, "", "File does not exist")
            content = p.read_text(encoding="utf-8")
            p.unlink()
            trash_store[f"trash:///{p.name}"] = (p, content)
            return CommandResult(0, "", "")
        if argv[:3] == ["gio", "trash", "--list"]:
            lines = "\n".join(f"{uri}\t{orig}" for uri, (orig, _content) in trash_store.items())
            return CommandResult(0, lines, "")
        if argv[:3] == ["gio", "trash", "--restore"] and len(argv) == 4:
            uri = argv[3]
            if uri not in trash_store:
                return CommandResult(1, "", "Not in trash")
            orig, content = trash_store.pop(uri)
            orig.parent.mkdir(parents=True, exist_ok=True)
            orig.write_text(content, encoding="utf-8")
            return CommandResult(0, "", "")
        return CommandResult(1, "", f"unexpected: {argv}")

    mgr = ScopedFileManager(allowed_dirs=[docs], trash_runner=fake_trash_runner)
    reg = ToolRegistry()
    reg.register_plugin(LocalFilesPlugin(allowed_dirs=[docs], manager=mgr))

    # 1) Default delete_file -> confirmation required -> moves to XDG Trash
    staged = await reg.dispatch("delete_file", {"path": str(draft)})
    assert staged["status"] == "confirmation_required"
    assert "trash" in staged["summary"].lower()
    assert "permanently" not in staged["summary"].lower()
    assert draft.exists()

    confirmed = await reg.dispatch("confirm_pending_action", {"token": staged["token"]})
    assert confirmed["status"] == "executed"
    res = confirmed["result"]
    assert res["status"] == "trashed"
    assert res["permanent"] is False
    assert res["restorable"] is True
    assert res["trash_uri"] == "trash:///draft.txt"
    assert not draft.exists()

    # 2) list_trash strictly filters out entries outside allowed_dirs
    listed = await reg.dispatch("list_trash", {})
    assert listed["status"] == "ok"
    assert listed["count"] == 1
    assert listed["items"][0]["trash_uri"] == "trash:///draft.txt"
    assert listed["items"][0]["original_path"] == str(draft.resolve())

    # 3) restore_trashed_file refuses restoring a file whose original path is outside allowed_dirs
    denied = await reg.dispatch("restore_trashed_file", {"target": "trash:///secret.txt"})
    assert denied["status"] == "error"
    assert "outside allowed directories" in denied["error"].lower()
    assert not (outside / "secret.txt").exists()

    # 4) restore_trashed_file with omitted target undoes the most recent trashed file
    restored = await reg.dispatch("restore_trashed_file", {})
    assert restored["status"] == "restored"
    assert restored["trash_uri"] == "trash:///draft.txt"
    assert draft.exists()
    assert draft.read_text(encoding="utf-8") == "hello draft"

    # 5) delete_file with permanent=True unlinks directly without calling gio trash
    trash_calls.clear()
    staged_perm = await reg.dispatch("delete_file", {"path": str(perm_file), "permanent": True})
    assert staged_perm["status"] == "confirmation_required"
    assert "permanently" in staged_perm["summary"].lower()

    conf_perm = await reg.dispatch("confirm_pending_action", {"token": staged_perm["token"]})
    assert conf_perm["status"] == "executed"
    assert conf_perm["result"] == {
        "status": "deleted",
        "permanent": True,
        "path": str(perm_file.resolve()),
    }
    assert not perm_file.exists()
    assert trash_calls == []


# ---------------------------------------------------------------------------
# Registry, Prompt & CLI Integration
# ---------------------------------------------------------------------------


def test_default_registry_prompt_and_setup_window_control_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(
        gemini_api_key="test-key",
        memory_db_path=tmp_path / "memory.db",
        history_db_path=tmp_path / "history.db",
    )
    reg = build_default_registry(settings)
    names = set(reg.list_names())

    expected_new_tools = {
        "list_audio_devices",
        "set_audio_device",
        "get_do_not_disturb",
        "set_do_not_disturb",
        "set_night_light",
        "get_power_status",
        "set_power_profile",
        "lock_screen",
        "system_power_action",
        "get_workspace_info",
        "list_windows",
        "focus_window",
        "minimize_window",
        "switch_workspace",
        "move_window_to_workspace",
        "list_trash",
        "restore_trashed_file",
    }
    assert expected_new_tools.issubset(names)

    # All tool schemas must compile cleanly into google-genai FunctionDeclarations
    genai_tools = reg.to_genai_tools()
    assert len(genai_tools) == 1
    assert len(genai_tools[0].function_declarations) == len(names)

    prompt = build_system_prompt()
    for token in (
        "list_audio_devices",
        "set_do_not_disturb",
        "set_night_light",
        "get_power_status",
        "system_power_action",
        "list_windows",
        "restore_trashed_file",
    ):
        assert token in prompt

    rc = cli(["setup-window-control"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Window & Workspace Control Setup" in out
