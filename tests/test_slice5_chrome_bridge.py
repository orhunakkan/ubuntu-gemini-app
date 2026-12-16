"""Automated tests for Chrome Extension Bridge, Native Messaging protocol, tab reuse, and SafetyGate."""

from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import stat
import threading
from typing import Any
from unittest.mock import AsyncMock

import pytest

from ubuntu_gemini_app.config import Settings
from ubuntu_gemini_app.live.prompt import build_system_prompt
from ubuntu_gemini_app.tools.browser import (
    BrowserControlPlugin,
    CDPBrowserController,
    ExtensionBrowserController,
    HybridBrowserController,
    find_matching_tab,
    normalize_browser_url,
)
from ubuntu_gemini_app.tools.chrome_bridge import (
    DEFAULT_EXTENSION_ID,
    NATIVE_HOST_NAME,
    ChromeBridgeError,
    ChromeExtensionBridgeServer,
    build_native_messaging_manifest,
    get_extension_id_from_manifest,
    install_native_messaging_manifests,
    remove_native_messaging_manifests,
)
from ubuntu_gemini_app.tools.chrome_native_host import (
    MAX_NATIVE_MESSAGE_BYTES,
    NativeMessagingShim,
    encode_native_message,
    read_native_message,
    write_native_message,
)
from ubuntu_gemini_app.tools.registry import ToolRegistry

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Manifest & Native Messaging host registration tests
# ---------------------------------------------------------------------------


def test_extension_manifest_is_valid_mv3_with_deterministic_id() -> None:
    manifest_path = REPO_ROOT / "chrome-extension" / "manifest.json"
    assert manifest_path.is_file()
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert data["manifest_version"] == 3
    assert "nativeMessaging" in data["permissions"]
    assert "tabs" in data["permissions"]
    assert "scripting" in data["permissions"]
    assert get_extension_id_from_manifest(manifest_path) == DEFAULT_EXTENSION_ID


def test_install_and_remove_native_messaging_manifests(tmp_path: Path) -> None:
    host_bin = tmp_path / "ubuntu-gemini-chrome-host"
    host_bin.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    nm_dir = tmp_path / "NativeMessagingHosts"

    written = install_native_messaging_manifests(
        host_executable=host_bin,
        extension_ids=[DEFAULT_EXTENSION_ID],
        target_dirs=[nm_dir],
    )
    assert len(written) == 1
    manifest_file = nm_dir / f"{NATIVE_HOST_NAME}.json"
    assert written[0] == manifest_file
    parsed = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert parsed == build_native_messaging_manifest(host_bin, [DEFAULT_EXTENSION_ID])
    assert parsed["allowed_origins"] == [f"chrome-extension://{DEFAULT_EXTENSION_ID}/"]

    removed = remove_native_messaging_manifests(target_dirs=[nm_dir])
    assert removed == [manifest_file]
    assert not manifest_file.exists()


# ---------------------------------------------------------------------------
# Native Messaging wire framing & end-to-end Unix socket bridge tests
# ---------------------------------------------------------------------------


def test_native_messaging_framing_roundtrip_and_limits() -> None:
    buf = io.BytesIO()
    payload = {"type": "hello", "extension_id": DEFAULT_EXTENSION_ID, "nested": {"x": 1}}
    write_native_message(buf, payload)
    buf.seek(0)
    assert read_native_message(buf) == payload
    assert read_native_message(buf) is None  # clean EOF

    with pytest.raises(ValueError, match="limit"):
        encode_native_message({"blob": "a" * (MAX_NATIVE_MESSAGE_BYTES + 10)})

    # Length 0 is invalid
    bad = io.BytesIO(b"\x00\x00\x00\x00")
    with pytest.raises(ValueError, match="Invalid native message length"):
        read_native_message(bad)


async def test_native_host_shim_and_bridge_server_e2e_over_0600_unix_socket(tmp_path: Path) -> None:
    sock_path = tmp_path / "chrome-bridge.sock"
    server = ChromeExtensionBridgeServer(sock_path)
    await server.start()

    try:
        # Verify strict 0600 socket permissions
        mode = stat.S_IMODE(os.stat(sock_path).st_mode)
        assert mode == 0o600

        # Create OS pipes simulating Chrome's stdin/stdout to the NativeMessagingShim
        c2h_r, c2h_w = os.pipe()
        h2c_r, h2c_w = os.pipe()
        shim_in = os.fdopen(c2h_r, "rb", buffering=0)
        chrome_out = os.fdopen(c2h_w, "wb", buffering=0)
        chrome_in = os.fdopen(h2c_r, "rb", buffering=0)
        shim_out = os.fdopen(h2c_w, "wb", buffering=0)

        shim = NativeMessagingShim(
            socket_path=sock_path,
            stdin=shim_in,
            stdout=shim_out,
            reconnect_interval=0.1,
        )
        shim_thread = threading.Thread(target=shim.run, daemon=True)
        shim_thread.start()

        # Extension sends hello to native host
        write_native_message(
            chrome_out,
            {"type": "hello", "extension_id": DEFAULT_EXTENSION_ID, "version": "1.0.0"},
        )

        # Wait until bridge server sees connected extension & hello handshake
        for _ in range(50):
            if server.is_connected and server.status()["extension_id"] == DEFAULT_EXTENSION_ID:
                break
            await asyncio.sleep(0.05)
        assert server.is_connected
        assert server.status()["extension_id"] == DEFAULT_EXTENSION_ID

        # Simulated extension listener reads messages from Chrome pipe and responds to RPC
        async def fake_extension_responder() -> None:
            while True:
                msg = await asyncio.to_thread(read_native_message, chrome_in)
                if msg is None:
                    return
                if msg.get("type") == "request":
                    if msg.get("method") == "list_tabs":
                        await asyncio.to_thread(
                            write_native_message,
                            chrome_out,
                            {
                                "type": "response",
                                "id": msg["id"],
                                "ok": True,
                                "result": {
                                    "status": "ok",
                                    "count": 1,
                                    "tabs": [
                                        {
                                            "tab_id": 42,
                                            "window_id": 7,
                                            "window_type": "app",
                                            "title": "YouTube Music",
                                            "url": "https://music.youtube.com/",
                                            "active": True,
                                        }
                                    ],
                                },
                            },
                        )
                    elif msg.get("method") == "fail_me":
                        await asyncio.to_thread(
                            write_native_message,
                            chrome_out,
                            {
                                "type": "response",
                                "id": msg["id"],
                                "ok": False,
                                "error": "Element not found",
                            },
                        )
                        return

        responder = asyncio.create_task(fake_extension_responder())

        # RPC success roundtrip
        tabs_resp = await server.request("list_tabs", {}, timeout=5.0)
        assert tabs_resp["count"] == 1
        assert tabs_resp["tabs"][0]["window_type"] == "app"
        assert tabs_resp["tabs"][0]["tab_id"] == 42

        # RPC error propagation
        with pytest.raises(ChromeBridgeError, match="Element not found"):
            await server.request("fail_me", {}, timeout=5.0)

        await responder

        # Closing Chrome's write pipe causes NativeMessagingShim to exit cleanly
        chrome_out.close()
        shim_thread.join(timeout=3.0)
        assert not shim_thread.is_alive()
        chrome_in.close()
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# Tab matching, URL reuse & scheme safety tests
# ---------------------------------------------------------------------------


def test_normalize_browser_url_blocks_unsafe_schemes() -> None:
    assert normalize_browser_url("music.youtube.com") == "https://music.youtube.com"
    assert normalize_browser_url("http://localhost:8000") == "http://localhost:8000"
    for bad in ("javascript:alert(1)", "file:///etc/passwd", "data:text/html,hi"):
        with pytest.raises(ValueError, match="Disallowed URL scheme"):
            normalize_browser_url(bad)


def test_find_matching_tab_prefers_webtoapp_window_and_avoids_clobbering() -> None:
    tabs = [
        {
            "tab_id": 10,
            "window_id": 1,
            "window_type": "normal",
            "active": False,
            "title": "YouTube Music",
            "url": "https://music.youtube.com/library",
        },
        {
            "tab_id": 20,
            "window_id": 2,
            "window_type": "app",
            "active": True,
            "title": "YouTube Music",
            "url": "https://music.youtube.com/watch?v=abc",
        },
        {
            "tab_id": 30,
            "window_id": 1,
            "window_type": "normal",
            "active": False,
            "title": "GitHub Repo 1",
            "url": "https://github.com/org/repo1",
        },
        {
            "tab_id": 40,
            "window_id": 3,
            "window_type": "app",
            "active": False,
            "title": "Google Flights",
            "url": "https://www.google.com/travel/flights/search?tfs=123",
        },
    ]

    # Root URL reuses the WebToApp 'app' window (tab 20) over the normal tab (tab 10)
    matched = find_matching_tab(tabs, "music.youtube.com")
    assert matched is not None
    assert matched["tab_id"] == 20

    # Path prefix matches Google Flights app window
    flights = find_matching_tab(tabs, "https://google.com/travel/flights")
    assert flights is not None
    assert flights["tab_id"] == 40

    # Different path on same host does NOT falsely reuse repo1 for repo2
    assert find_matching_tab(tabs, "https://github.com/org/repo2") is None


# ---------------------------------------------------------------------------
# ExtensionBrowserController, HybridBrowserController & SafetyGate tests
# ---------------------------------------------------------------------------


class FakeBridge:
    def __init__(self, connected: bool = True) -> None:
        self._connected = connected
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.tabs: list[dict[str, Any]] = [
            {
                "tab_id": 101,
                "window_id": 5,
                "window_type": "app",
                "window_focused": True,
                "active": True,
                "title": "YouTube Music",
                "url": "https://music.youtube.com/",
            },
            {
                "tab_id": 102,
                "window_id": 6,
                "window_type": "app",
                "window_focused": False,
                "active": True,
                "title": "Google Keep",
                "url": "https://keep.google.com/",
            },
        ]

    @property
    def is_connected(self) -> bool:
        return self._connected

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        payload = dict(params or {})
        self.calls.append((method, payload))
        if method == "list_tabs":
            return {"status": "ok", "backend": "chrome_extension", "count": len(self.tabs), "tabs": self.tabs}
        if method == "focus_tab":
            tid = payload["tab_id"]
            tab = next(t for t in self.tabs if t["tab_id"] == tid)
            return {"status": "focused", "backend": "chrome_extension", **tab}
        if method == "open_url":
            return {
                "status": "ok",
                "backend": "chrome_extension",
                "reused": False,
                "tab_id": 999,
                "url": payload["url"],
                "title": "New Page",
            }
        if method == "read_page":
            return {
                "status": "ok",
                "backend": "chrome_extension",
                "tab_id": payload.get("tab_id", 101),
                "url": "https://music.youtube.com/",
                "title": "YouTube Music",
                "text": "Home\nQuick picks\nLo-Fi Beats",
                "truncated": False,
                "interactive_elements": [
                    {"kind": "search", "label": "Search songs, albums, artists, podcasts", "selector": "#input"},
                    {"kind": "button", "label": "Play Lo-Fi Beats"},
                ],
            }
        if method == "click":
            return {
                "status": "clicked",
                "backend": "chrome_extension",
                "tab_id": payload.get("tab_id", 101),
                "target": payload["selector_or_text"],
            }
        if method == "fill":
            return {
                "status": "filled",
                "backend": "chrome_extension",
                "tab_id": payload.get("tab_id", 101),
                "field": payload["field"],
                "chars": len(payload["value"]),
                "pressed_enter": payload["press_enter"],
            }
        if method == "run_action":
            return {
                "status": "ok",
                "backend": "chrome_extension",
                "tab_id": payload.get("tab_id", 101),
                "action": payload["action"],
            }
        if method == "close_tab":
            return {
                "status": "closed",
                "backend": "chrome_extension",
                "tab_id": payload["tab_id"],
                "window_type": "app",
                "title": "Google Keep",
            }
        raise ChromeBridgeError(f"Unhandled fake method: {method}")


async def test_extension_bridge_tools_tab_reuse_spa_payloads_and_safety_gate() -> None:
    settings = Settings(_env_file=None, BROWSER_BACKEND="auto")
    bridge = FakeBridge(connected=True)
    reg = ToolRegistry()
    reg.register_plugin(BrowserControlPlugin(settings, chrome_bridge=bridge))

    # 1. List tabs includes window_type ('app')
    tabs = await reg.dispatch("browser_list_tabs", {})
    assert tabs["count"] == 2
    assert tabs["tabs"][0]["window_type"] == "app"

    # 2. Opening music.youtube.com with reuse_matching=True focuses existing WebToApp tab 101
    opened_existing = await reg.dispatch("browser_open_url", {"url": "music.youtube.com"})
    assert opened_existing["status"] == "focused"
    assert opened_existing["tab_id"] == 101
    assert opened_existing["reused"] is True
    assert not any(m == "open_url" for m, _ in bridge.calls)

    # 3. Opening a new site calls open_url
    opened_new = await reg.dispatch("browser_open_url", {"url": "https://example.org/docs"})
    assert opened_new["reused"] is False
    assert opened_new["tab_id"] == 999

    # 4. Read page returns visible text + structured interactive elements
    page = await reg.dispatch("browser_read_page", {"tab_id": 101})
    assert "Lo-Fi Beats" in page["text"]
    assert any(el["kind"] == "search" for el in page["interactive_elements"])

    # 5. SPA fill passes press_enter=True cleanly
    filled = await reg.dispatch(
        "browser_fill",
        {"field": "Search", "value": "Lo-Fi beats", "tab_id": 101, "press_enter": True},
    )
    assert filled["status"] == "filled"
    assert filled["pressed_enter"] is True
    assert ("fill", {"field": "Search", "value": "Lo-Fi beats", "press_enter": True, "tab_id": 101}) in bridge.calls

    # 6. Non-destructive click runs immediately
    clicked = await reg.dispatch("browser_click", {"selector_or_text": "Play Lo-Fi Beats", "tab_id": 101})
    assert clicked["status"] == "clicked"

    # 7. High-impact actions enforce SafetyGate CONFIRM_REQUIRED
    for risky_text in ("Send email", "Submit order", "Purchase now", "Delete note"):
        staged = await reg.dispatch("browser_click", {"selector_or_text": risky_text, "tab_id": 102})
        assert staged["status"] == "confirmation_required"
        await reg.dispatch("cancel_pending_action", {"token": staged["token"]})

    for risky_act, extra in (("submit", {}), ("evaluate", {"script": "document.title"})):
        staged = await reg.dispatch("browser_run_action", {"action": risky_act, "tab_id": 101, **extra})
        assert staged["status"] == "confirmation_required"
        await reg.dispatch("cancel_pending_action", {"token": staged["token"]})

    # 8. browser_close_tab ALWAYS requires confirmation and asks about saved work
    close_staged = await reg.dispatch("browser_close_tab", {"tab_id": 102})
    assert close_staged["status"] == "confirmation_required"
    assert "saved" in close_staged["summary"].lower()
    assert not any(m == "close_tab" for m, _ in bridge.calls)

    # Confirming executes close_tab exactly once
    closed = await reg.dispatch("confirm_pending_action", {"token": close_staged["token"]})
    assert closed["status"] == "executed"
    assert closed["result"]["status"] == "closed"
    assert closed["result"]["tab_id"] == 102


async def test_hybrid_controller_auto_never_spawns_isolated_cdp_when_disconnected() -> None:
    settings = Settings(_env_file=None, BROWSER_BACKEND="auto", CDP_URL=None)
    disconnected_bridge = FakeBridge(connected=False)
    cdp_mock = AsyncMock(spec=CDPBrowserController)

    ctrl = HybridBrowserController(
        settings,
        chrome_bridge=disconnected_bridge,
        cdp_controller=cdp_mock,
    )
    res = await ctrl.browser_list_tabs()
    assert res["status"] == "error"
    assert "not connected" in res["error"].lower()
    cdp_mock.browser_list_tabs.assert_not_awaited()

    # Explicit BROWSER_BACKEND=cdp DOES route to CDP
    cdp_settings = Settings(_env_file=None, BROWSER_BACKEND="cdp")
    cdp_mock.browser_list_tabs.return_value = {"status": "ok", "backend": "cdp", "count": 0, "tabs": []}
    ctrl_cdp = HybridBrowserController(
        cdp_settings,
        chrome_bridge=disconnected_bridge,
        cdp_controller=cdp_mock,
    )
    cdp_res = await ctrl_cdp.browser_list_tabs()
    assert cdp_res["backend"] == "cdp"
    cdp_mock.browser_list_tabs.assert_awaited_once()


def test_system_prompt_contains_tightened_tool_routing_rules() -> None:
    prompt = build_system_prompt("Orhun")
    assert "gmail_*" in prompt
    assert "calendar_*" in prompt
    assert "drive_search" in prompt
    assert "docs_*" in prompt
    assert "tasks_*" in prompt
    assert "media_control" in prompt
    assert "browser_list_tabs" in prompt
    assert "open_app" in prompt
    assert "browser_close_tab" in prompt
