"""Automated unit tests for Slice 4: CDP Browser, Native App Adapters, MCP bridge, and full schema check."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from google.genai import types
import pytest

from ubuntu_gemini_app.config import Settings
from ubuntu_gemini_app.main import build_default_registry
from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.browser import BrowserControlPlugin, CDPBrowserController
from ubuntu_gemini_app.tools.native.mcp_bridge import load_mcp_server_configs
from ubuntu_gemini_app.tools.native.media import MPRISMediaPlugin
from ubuntu_gemini_app.tools.native.terminal import (
    TerminalRunnerPlugin,
    classify_shell_command,
)
from ubuntu_gemini_app.tools.native.ubuntu_apps import UbuntuAppsUtilityPlugin
from ubuntu_gemini_app.tools.registry import ToolRegistry
from ubuntu_gemini_app.tools.system import CommandResult


# ---------------------------------------------------------------------------
# Browser / CDP Controller tests
# ---------------------------------------------------------------------------


class FakeLocator:
    def __init__(self, count_val: int = 1) -> None:
        self._count = count_val
        self.clicked = 0
        self.filled: list[str] = []

    @property
    def first(self) -> FakeLocator:
        return self

    async def count(self) -> int:
        return self._count

    async def click(self, timeout: int = 8000) -> None:
        self.clicked += 1

    async def fill(self, value: str, timeout: int = 8000) -> None:
        self.filled.append(value)


class FakePage:
    def __init__(self, url: str = "https://www.google.com/travel/flights") -> None:
        self.url = url
        self._title = "Google Flights"
        self.locator_map: dict[str, FakeLocator] = {}
        self.keyboard = SimpleNamespace(press=AsyncMock())

    async def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 20000) -> None:
        self.url = url

    async def title(self) -> str:
        return self._title

    async def evaluate(self, script: str) -> Any:
        if "innerText" in script:
            return "Flights to Tokyo\nNonstop from $650"
        return {"ran": script}

    def locator(self, selector: str) -> FakeLocator:
        return self.locator_map.setdefault(selector, FakeLocator(1))

    def get_by_role(self, role: str, name: str) -> FakeLocator:
        return self.locator_map.setdefault(f"{role}:{name}", FakeLocator(1))

    def get_by_label(self, label: str, exact: bool = False) -> FakeLocator:
        return self.locator_map.setdefault(f"label:{label}", FakeLocator(1))

    def get_by_placeholder(self, text: str, exact: bool = False) -> FakeLocator:
        return self.locator_map.setdefault(f"placeholder:{text}", FakeLocator(0))

    def get_by_text(self, text: str, exact: bool = False) -> FakeLocator:
        return self.locator_map.setdefault(f"text:{text}", FakeLocator(1))

    async def go_back(self, **kwargs: Any) -> None:
        self.url = "https://www.google.com/"

    async def go_forward(self, **kwargs: Any) -> None:
        pass

    async def reload(self, **kwargs: Any) -> None:
        pass


async def test_browser_controller_mode_a_and_confirmation_gating(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        CHROME_PROFILE_DIR=tmp_path / "chrome-profile",
        CHROME_CDP_PORT=9333,
    )
    ctrl = CDPBrowserController(settings)
    assert ctrl.cdp_endpoint == "http://127.0.0.1:9333"

    page = FakePage()
    fake_ctx = SimpleNamespace(pages=[page], new_page=AsyncMock(return_value=page))
    fake_browser = SimpleNamespace(
        contexts=[fake_ctx],
        is_connected=lambda: True,
        new_context=AsyncMock(return_value=fake_ctx),
    )
    ctrl._ensure_browser = AsyncMock(return_value=fake_browser)  # type: ignore[method-assign]

    reg = ToolRegistry()
    reg.register_plugin(BrowserControlPlugin(settings, controller=ctrl))

    # Open URL & read page (reuses matching already-open Google Flights tab by default)
    opened = await reg.dispatch("browser_open_url", {"url": "google.com/travel/flights"})
    assert opened["reused"] is True
    assert "google.com/travel/flights" in opened["url"]

    tabs = await reg.dispatch("browser_list_tabs", {})
    assert tabs["count"] == 1

    read = await reg.dispatch("browser_read_page", {"tab_id": 0})
    assert "Tokyo" in read["text"]

    # Fill & click non-destructive button run immediately
    filled = await reg.dispatch("browser_fill", {"field": "Where to?", "value": "Tokyo"})
    assert filled["status"] == "filled"
    clicked = await reg.dispatch("browser_click", {"selector_or_text": "Explore"})
    assert clicked["status"] == "clicked"

    # High-impact click ("Purchase" / "Submit" / "Send") MUST require confirmation!
    risky_click = await reg.dispatch("browser_click", {"selector_or_text": "Purchase ticket"})
    assert risky_click["status"] == "confirmation_required"
    assert page.locator_map.get("button:Purchase ticket") is None

    # Cancel confirmation -> never clicked
    cancelled = await reg.dispatch("cancel_pending_action", {"token": risky_click["token"]})
    assert cancelled["status"] == "cancelled"

    # JS evaluate MUST require confirmation!
    js_staged = await reg.dispatch(
        "browser_run_action", {"action": "evaluate", "script": "() => 1 + 1"}
    )
    assert js_staged["status"] == "confirmation_required"


# ---------------------------------------------------------------------------
# Native Adapter 1: Scoped Terminal / Shell Runner tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        "ls -la",
        "df -h",
        "free -m",
        "git status",
        "git log -n 5",
        "systemctl --user status pipewire",
        "nmcli device status",
        "wpctl get-volume @DEFAULT_AUDIO_SINK@",
        "web-to-app list",
    ],
)
def test_shell_classifier_allows_read_only_commands(cmd: str) -> None:
    assert classify_shell_command(cmd) == RiskTier.READ


@pytest.mark.parametrize(
    "cmd",
    [
        "rm -rf /tmp/foo",
        "ls -la | grep secret",
        "echo hi > out.txt",
        "git push origin main",
        "git branch -D old-branch",
        "nmcli radio wifi off",
        "wpctl set-volume @DEFAULT_AUDIO_SINK@ 0.5",
        "sudo apt update",
        "ls; rm file",
        "echo $(cat /etc/passwd)",
    ],
)
def test_shell_classifier_requires_confirmation_for_mutating_or_chained(cmd: str) -> None:
    assert classify_shell_command(cmd) == RiskTier.CONFIRM_REQUIRED


async def test_terminal_plugin_enforces_safety_gate() -> None:
    ran: list[list[str]] = []

    def fake_runner(argv: list[str], stdin_text: str | None) -> CommandResult:
        ran.append(argv)
        return CommandResult(0, "ok-output", "")

    reg = ToolRegistry()
    reg.register_plugin(TerminalRunnerPlugin(runner=fake_runner))

    # Read-only executes immediately
    res = await reg.dispatch("run_shell_command", {"command": "uname -a"})
    assert res["status"] == "ok"
    assert len(ran) == 1

    # Mutating command blocks behind SafetyGate
    staged = await reg.dispatch("run_shell_command", {"command": "rm /tmp/demo.txt"})
    assert staged["status"] == "confirmation_required"
    assert len(ran) == 1

    confirmed = await reg.dispatch("confirm_pending_action", {"token": staged["token"]})
    assert confirmed["status"] == "executed"
    assert len(ran) == 2


# ---------------------------------------------------------------------------
# Native Adapter 2 & 3: MPRIS Media & Local Ubuntu Apps / Utilities
# ---------------------------------------------------------------------------


async def test_native_mpris_and_ubuntu_apps_plugins(tmp_path: Path) -> None:
    def fake_gdbus(argv: list[str], stdin_text: str | None) -> CommandResult:
        if any("ListNames" in a for a in argv):
            return CommandResult(0, "(['org.mpris.MediaPlayer2.vlc'],)", "")
        return CommandResult(0, "()", "")

    launched: list[list[str]] = []
    (tmp_path / "ubuntu-update-hub").mkdir()
    (tmp_path / "ubuntu-web-to-app").mkdir()

    reg = ToolRegistry()
    reg.register_plugin(MPRISMediaPlugin(runner=fake_gdbus))
    reg.register_plugin(
        UbuntuAppsUtilityPlugin(
            ubuntu_apps_dir=tmp_path,
            runner=lambda argv, _: CommandResult(0, "", ""),
            launcher=lambda argv: (launched.append(argv) or 777),
        )
    )

    players = await reg.dispatch("media_list_players", {})
    assert players["players"][0]["short_name"] == "vlc"
    assert (await reg.dispatch("media_seek", {"offset_seconds": 15}))["status"] == "ok"
    assert (await reg.dispatch("media_set_player_volume", {"percent": 80}))["volume_percent"] == 80

    suite = await reg.dispatch("list_ubuntu_apps_suite", {})
    assert "ubuntu-update-hub" in suite["projects"]

    wta = await reg.dispatch("run_web_to_app", {"slug": "keep"})
    assert wta["status"] == "launched"
    assert launched[-1][-2:] == ["run", "keep"]

    util = await reg.dispatch("open_ubuntu_utility", {"utility": "update_hub"})
    assert util["status"] == "launched"
    assert launched[-1] == ["gtk-launch", "io.github.orhunakkan.UpdateHub"]

    notif = await reg.dispatch("send_desktop_notification", {"title": "Hi", "body": "Ready"})
    assert notif["status"] == "sent"


# ---------------------------------------------------------------------------
# Optional MCP Bridge config parser & Full-Registry Schema Verification
# ---------------------------------------------------------------------------


def test_load_mcp_server_configs(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        '[mcp_servers.notes]\n'
        'command = "npx"\n'
        'args = ["-y", "@example/notes-mcp"]\n'
        'risk_tier = "SAFE_MUTATE"\n'
        '[mcp_servers.notes.env]\n'
        'NOTES_DIR = "/home/user/notes"\n',
        encoding="utf-8",
    )
    configs = load_mcp_server_configs(cfg_file)
    assert len(configs) == 1
    assert configs[0].name == "notes"
    assert configs[0].command == "npx"
    assert configs[0].default_risk_tier == RiskTier.SAFE_MUTATE
    assert configs[0].env == {"NOTES_DIR": "/home/user/notes"}


def test_full_default_registry_all_slices_valid_genai_schemas() -> None:
    settings = Settings(_env_file=None, GEMINI_API_KEY="test-key")
    reg = build_default_registry(settings)
    genai_tools = reg.to_genai_tools()
    assert len(genai_tools) == 1
    decls = genai_tools[0].function_declarations
    assert decls is not None

    names = [d.name for d in decls]
    # No duplicate tool names across Slices 1-4
    assert len(names) == len(set(names))
    # Spot check representative tools from all 4 slices
    expected = {
        "confirm_pending_action",
        "cancel_pending_action",
        "open_app",
        "set_volume",
        "search_files",
        "delete_file",
        "gmail_search",
        "gmail_send",
        "calendar_create_event",
        "docs_append",
        "tasks_add",
        "browser_open_url",
        "browser_click",
        "run_shell_command",
        "media_list_players",
        "open_ubuntu_utility",
    }
    assert expected <= set(names)
    for decl in decls:
        assert decl.behavior == types.Behavior.NON_BLOCKING
        assert decl.description
