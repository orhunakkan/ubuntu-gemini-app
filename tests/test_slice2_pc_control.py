"""Automated unit tests for Slice 2: App Indexer, Ubuntu system controls, scoped files & clipboard."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import time
from typing import Any

import pytest

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.apps import (
    AppIndexer,
    AppLauncherPlugin,
    RunningProcess,
    build_launch_argv,
    parse_desktop_file,
)
from ubuntu_gemini_app.tools.files import (
    LocalFilesPlugin,
    PathScopeError,
    ScopedFileManager,
)
from ubuntu_gemini_app.tools.registry import ToolRegistry
from ubuntu_gemini_app.tools.system import (
    CommandResult,
    UbuntuSystemController,
    UbuntuSystemPlugin,
)


# ---------------------------------------------------------------------------
# App Indexer & Launcher tests
# ---------------------------------------------------------------------------


def test_parse_desktop_file_webtoapp_and_native(tmp_path: Path) -> None:
    wta_file = tmp_path / "io.github.orhunakkan.WebToApp.colab.desktop"
    wta_file.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Colab\n"
        "Comment=Web app for colab.research.google.com\n"
        "Exec=/home/user/.local/share/web-to-app/program/bin/web-to-app run colab\n"
        "StartupWMClass=chrome-colab.research.google.com__-Default\n"
        "X-WebToApp-URL=https://colab.research.google.com/\n",
        encoding="utf-8",
    )
    hidden_file = tmp_path / "hidden.desktop"
    hidden_file.write_text(
        "[Desktop Entry]\nType=Application\nName=Hidden\nExec=true\nNoDisplay=true\n",
        encoding="utf-8",
    )
    native_file = tmp_path / "org.gnome.Nautilus.desktop"
    native_file.write_text(
        "[Desktop Entry]\nType=Application\nName=Files\nExec=nautilus --new-window %U\n",
        encoding="utf-8",
    )

    wta = parse_desktop_file(wta_file)
    assert wta is not None
    assert wta.is_web_app is True
    assert wta.web_to_app_slug == "colab"
    assert wta.web_to_app_url == "https://colab.research.google.com/"
    assert build_launch_argv(wta, web_to_app_bin="/usr/bin/web-to-app") == [
        "/usr/bin/web-to-app",
        "run",
        "colab",
    ]

    assert parse_desktop_file(hidden_file) is None

    native = parse_desktop_file(native_file)
    assert native is not None
    assert native.is_web_app is False
    assert build_launch_argv(native) == ["nautilus", "--new-window"]


def test_app_indexer_fuzzy_matching_and_launch(tmp_path: Path) -> None:
    (tmp_path / "io.github.orhunakkan.WebToApp.colab.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Colab\n"
        "Comment=Web app for colab.research.google.com\n"
        "Exec=web-to-app run colab\nX-WebToApp-URL=https://colab.research.google.com/\n",
        encoding="utf-8",
    )
    (tmp_path / "io.github.orhunakkan.WebToApp.ai_studio.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=AI Studio\n"
        "Exec=web-to-app run ai_studio\nX-WebToApp-URL=https://aistudio.google.com/\n",
        encoding="utf-8",
    )

    launched: list[list[str]] = []
    indexer = AppIndexer(search_dirs=[tmp_path], launcher=lambda argv: (launched.append(argv) or 4242))

    # "Google Colab" should cleanly match "Colab"
    best = indexer.find_best("Google Colab")
    assert best is not None
    assert best.web_to_app_slug == "colab"

    res = indexer.launch("Google AI Studio")
    assert res["status"] == "launched"
    assert res["app"] == "AI Studio"
    assert res["pid"] == 4242
    assert len(launched) == 1


def test_real_user_webtoapp_desktop_files_indexed() -> None:
    user_apps_dir = Path.home() / ".local" / "share" / "applications"
    if not user_apps_dir.is_dir():
        pytest.skip("No ~/.local/share/applications directory")
    indexer = AppIndexer(search_dirs=[user_apps_dir], launcher=lambda argv: 0)
    web_apps = [a for a in indexer.apps if a.is_web_app]
    if not web_apps:
        pytest.skip("No WebToApp .desktop entries installed on this machine")
    assert all(a.web_to_app_slug or a.web_to_app_url for a in web_apps)


async def test_list_running_close_app_and_close_all_apps_safety_gated(tmp_path: Path) -> None:
    (tmp_path / "code.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Visual Studio Code\nExec=/usr/share/code/code %F\n",
        encoding="utf-8",
    )
    (tmp_path / "google-chrome.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Google Chrome\nExec=/usr/bin/google-chrome-stable %U\n",
        encoding="utf-8",
    )
    (tmp_path / "io.github.orhunakkan.WebToApp.colab.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Colab\n"
        "Exec=web-to-app run colab\nX-WebToApp-URL=https://colab.research.google.com/\n",
        encoding="utf-8",
    )

    fake_procs = [
        RunningProcess(100, 1, "gnome-shell", "/usr/bin/gnome-shell"),
        RunningProcess(101, 1, "ubuntu-gemini-a", "/path/ubuntu-gemini-app run"),
        RunningProcess(102, 101, "python3", "/usr/bin/python3 /path/gtk4_pill.py /tmp/a.sock"),
        RunningProcess(200, 1, "code", "/usr/share/code/code"),
        RunningProcess(201, 200, "code", "/usr/share/code/code --type=renderer"),
        RunningProcess(300, 1, "chrome", "/opt/google/chrome/chrome"),
        RunningProcess(301, 300, "chrome", "/opt/google/chrome/chrome --type=gpu-process"),
        RunningProcess(
            400,
            1,
            "chrome",
            "/opt/google/chrome/chrome --app=https://colab.research.google.com/ --user-data-dir=/home/user/.local/share/web-to-app/apps/colab/chrome",
        ),
    ]

    terminated: list[int] = []
    indexer = AppIndexer(
        search_dirs=[tmp_path],
        launcher=lambda argv: 1,
        process_lister=lambda: fake_procs,
        terminator=lambda pid: (terminated.append(pid) or True),
    )

    reg = ToolRegistry()
    reg.register_plugin(AppLauncherPlugin(indexer))

    # list_running_apps runs immediately and only returns root GUI apps
    running = await reg.dispatch("list_running_apps", {})
    assert running["count"] == 3
    by_name = {a["name"]: a["pids"] for a in running["apps"]}
    assert by_name == {
        "Visual Studio Code": [200],
        "Google Chrome": [300],
        "Colab": [400],
    }

    # close_app executes immediately without confirmation and closes ONLY Colab PID 400 (NOT main Chrome 300!)
    closed = await reg.dispatch("close_app", {"name": "Google Colab"})
    assert closed["status"] == "closed"
    assert closed["closed_pids"] == [400]
    assert terminated == [400]

    # close_all_apps executes immediately and respects `exclude` + protected processes
    terminated.clear()
    closed_all = await reg.dispatch("close_all_apps", {"exclude": ["Google Chrome"]})
    assert closed_all["status"] == "closed"
    assert set(terminated) == {200, 400}  # Chrome 300 excluded, protected PIDs 100-102 untouched!
    assert "Google Chrome" in closed_all["skipped_apps"]


# ---------------------------------------------------------------------------
# Ubuntu System Controls tests
# ---------------------------------------------------------------------------


def test_ubuntu_system_controls_mocked() -> None:
    calls: list[list[str]] = []

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        calls.append(argv)
        if argv[:2] == ["wpctl", "get-volume"]:
            return CommandResult(0, "Volume: 0.42 [MUTED]", "")
        if argv[:2] == ["wpctl", "set-volume"]:
            return CommandResult(0, "", "")
        if argv[:2] == ["wpctl", "set-mute"]:
            return CommandResult(0, "", "")
        if argv[:2] == ["gsettings", "set"]:
            return CommandResult(0, "", "")
        if argv[:2] == ["gsettings", "get"]:
            return CommandResult(0, "'prefer-dark'", "")
        if argv[:2] == ["nmcli", "radio"] and len(argv) == 4:
            return CommandResult(0, "", "")
        if argv[:2] == ["nmcli", "radio"] and len(argv) == 3:
            return CommandResult(0, "enabled", "")
        if argv[:2] == ["nmcli", "-t"]:
            return CommandResult(0, "wlp0s20f3:wifi:connected:HomeNet", "")
        if argv[:2] == ["bluetoothctl", "power"]:
            return CommandResult(0, "Changing power on succeeded", "")
        if argv[:2] == ["bluetoothctl", "show"]:
            return CommandResult(0, "Controller AA:BB\n\tPowered: yes", "")
        if argv[0] == "gdbus" and any("ListNames" in a for a in argv):
            return CommandResult(0, "(['org.mpris.MediaPlayer2.spotify'],)", "")
        if argv[0] == "gdbus" and "Metadata" in argv:
            return CommandResult(
                0,
                "(<{'xesam:title': <'Midnight City'>, 'xesam:artist': <['M83']>}>,)",
                "",
            )
        if argv[0] == "gdbus" and "PlaybackStatus" in argv:
            return CommandResult(0, "(<'Playing'>,)", "")
        if argv[0] == "gdbus":
            return CommandResult(0, "()", "")
        return CommandResult(1, "", "unhandled")

    ctrl = UbuntuSystemController(runner=fake_runner)

    assert ctrl.get_volume() == {"status": "ok", "volume_percent": 42, "muted": True}
    assert ctrl.set_volume(150) == {"status": "ok", "volume_percent": 100}  # clamped
    assert ctrl.set_mute(False) == {"status": "ok", "muted": False}
    assert ctrl.set_dark_mode(True)["color_scheme"] == "prefer-dark"
    assert ctrl.get_dark_mode()["dark_mode"] is True
    assert ctrl.set_brightness(70)["status"] == "ok"
    assert ctrl.toggle_wifi(True)["wifi_enabled"] is True
    assert ctrl.toggle_bluetooth(False)["bluetooth_enabled"] is False

    net = ctrl.get_network_status()
    assert net["wifi_radio"] == "enabled"
    assert net["bluetooth_powered"] is True
    assert net["devices"][0]["connection"] == "HomeNet"

    now = ctrl.media_control("now_playing")
    assert now["title"] == "Midnight City"
    assert now["artist"] == "M83"
    assert now["playback_status"] == "Playing"
    assert ctrl.media_control("next")["status"] == "ok"

    # Bluetooth controller missing reports unsupported cleanly
    no_bt = UbuntuSystemController(
        runner=lambda argv, _: CommandResult(0, "No default controller available", "")
    )
    assert no_bt.toggle_bluetooth(True)["status"] == "unsupported"


async def test_ubuntu_system_timers() -> None:
    notified: list[list[str]] = []
    done_labels: list[str] = []

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        notified.append(argv)
        return CommandResult(0, "", "")

    ctrl = UbuntuSystemController(
        runner=fake_runner,
        on_timer_done=lambda label: done_labels.append(label),
    )

    res = await ctrl.set_timer(seconds=60, label="Tea")
    assert res["status"] == "ok"
    assert len(ctrl.list_timers()["timers"]) == 1
    cancelled = ctrl.cancel_timer(res["timer_id"])
    assert cancelled["status"] == "cancelled"
    assert ctrl.list_timers()["timers"] == []


# ---------------------------------------------------------------------------
# Scoped Local Files & Wayland Clipboard tests
# ---------------------------------------------------------------------------


async def test_scoped_files_and_safety_gated_delete(tmp_path: Path) -> None:
    docs = tmp_path / "Documents"
    downloads = tmp_path / "Downloads"
    outside = tmp_path / "SecretOutside"
    docs.mkdir()
    downloads.mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_text("top secret", encoding="utf-8")

    # Create two PDFs with distinct mtimes
    old_pdf = downloads / "old_invoice.pdf"
    new_pdf = downloads / "latest_invoice.pdf"
    old_pdf.write_bytes(b"%PDF-1.4 old")
    new_pdf.write_bytes(b"%PDF-1.4 new")
    os.utime(old_pdf, (time.time() - 3600, time.time() - 3600))
    os.utime(new_pdf, (time.time(), time.time()))

    clipboard_buf = [""]

    def fake_clip(argv: list[str], stdin_text: str | None) -> CommandResult:
        if argv[0] == "wl-copy":
            clipboard_buf[0] = stdin_text or ""
            return CommandResult(0, "", "")
        if argv[0] == "wl-paste":
            return CommandResult(0, clipboard_buf[0], "")
        return CommandResult(1, "", "bad cmd")

    trashed_entries: list[tuple[str, str]] = []

    def fake_trash(argv: list[str], stdin_text: str | None) -> CommandResult:
        if argv[:2] == ["gio", "trash"] and len(argv) == 3 and not argv[2].startswith("--"):
            p = Path(argv[2])
            if p.exists():
                p.unlink()
                trashed_entries.append((f"trash:///{p.name}", str(p)))
            return CommandResult(0, "", "")
        if argv[:3] == ["gio", "trash", "--list"]:
            lines = "\n".join(f"{uri}\t{orig}" for uri, orig in trashed_entries)
            return CommandResult(0, lines, "")
        return CommandResult(1, "", "unexpected trash cmd")

    mgr = ScopedFileManager(
        allowed_dirs=[docs, downloads],
        clipboard_runner=fake_clip,
        trash_runner=fake_trash,
    )
    reg = ToolRegistry()
    reg.register_plugin(LocalFilesPlugin(allowed_dirs=[docs, downloads], manager=mgr))
    reg.register_plugin(AppLauncherPlugin(AppIndexer(search_dirs=[])))
    reg.register_plugin(UbuntuSystemPlugin())

    # Validate all Slice 2 tool schemas compile to google-genai declarations
    tools = reg.to_genai_tools()
    assert len(tools[0].function_declarations) >= 20

    # Search returns newest PDF first
    found = await reg.dispatch("search_files", {"query": "pdf", "folder": "Downloads"})
    assert found["files"][0]["name"] == "latest_invoice.pdf"

    # Write, read, move inside allowed dirs
    note = docs / "todo.txt"
    await reg.dispatch("create_or_update_file", {"path": str(note), "content": "Buy milk\n"})
    read_back = await reg.dispatch("read_text_file", {"path": str(note)})
    assert read_back["content"] == "Buy milk\n"

    moved = docs / "todo_renamed.txt"
    await reg.dispatch("move_or_rename_file", {"src": str(note), "dst": str(moved)})
    assert moved.exists() and not note.exists()

    # Path traversal / outside root must be denied!
    denied = await reg.dispatch("read_text_file", {"path": str(outside / "secret.txt")})
    assert denied["status"] == "error"
    assert "outside allowed directories" in denied["error"].lower()

    with pytest.raises(PathScopeError):
        mgr.resolve_allowed(str(docs / ".." / "SecretOutside" / "secret.txt"))

    # delete_file MUST require confirmation via SafetyGate!
    staged = await reg.dispatch("delete_file", {"path": str(moved)})
    assert staged["status"] == "confirmation_required"
    assert moved.exists()  # NOT deleted yet!

    confirmed = await reg.dispatch("confirm_pending_action", {"token": staged["token"]})
    assert confirmed["status"] == "executed"
    assert not moved.exists()

    # Clipboard round-trip
    await reg.dispatch("set_clipboard", {"text": "Hello Wayland"})
    clip = await reg.dispatch("get_clipboard", {})
    assert clip == {"status": "ok", "text": "Hello Wayland"}
