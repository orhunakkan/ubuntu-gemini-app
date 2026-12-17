"""Offline unit tests for location awareness: GeoClue2, IP fallback, caching, tools, prompt, IPC, CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ubuntu_gemini_app.config import Settings, load_settings
from ubuntu_gemini_app.config_store import EDITABLE_PREF_KEYS, load_preferences, save_preferences
from ubuntu_gemini_app.live.prompt import build_system_prompt
from ubuntu_gemini_app.live.session import GeminiLiveSession
from ubuntu_gemini_app.main import VoiceAgentDaemon, build_default_registry, cli
from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.location import LocationInfo, LocationPlugin, LocationProvider
from ubuntu_gemini_app.tools.registry import ToolRegistry
from ubuntu_gemini_app.tools.system import CommandResult


def _make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "GEMINI_API_KEY": "test-key",
        "PREFERENCES_PATH": tmp_path / "preferences.toml",
        "MEMORY_DB_PATH": tmp_path / "memory.db",
        "HISTORY_DB_PATH": tmp_path / "history.db",
        "AUDIT_DB_PATH": tmp_path / "audit.db",
        "USAGE_DB_PATH": tmp_path / "usage.db",
        "REMINDERS_PATH": tmp_path / "reminders.json",
        "IPC_SOCKET_PATH": tmp_path / "agent.sock",
        "CHROME_BRIDGE_SOCKET_PATH": tmp_path / "chrome.sock",
        "ENABLE_UI": False,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


# ---------------------------------------------------------------------------
# 1. Config & preferences persistence
# ---------------------------------------------------------------------------


def test_location_prefs_are_editable_and_roundtrip(tmp_path: Path) -> None:
    assert "location_mode" in EDITABLE_PREF_KEYS
    assert "user_location" in EDITABLE_PREF_KEYS

    prefs_file = tmp_path / "preferences.toml"
    saved = save_preferences(
        prefs_file,
        {"location_mode": "manual", "user_location": "Chicago, IL 60611"},
    )
    assert saved["location_mode"] == "manual"
    assert saved["user_location"] == "Chicago, IL 60611"

    loaded = load_preferences(prefs_file)
    assert loaded["location_mode"] == "manual"
    assert loaded["user_location"] == "Chicago, IL 60611"

    settings = load_settings(env_file=tmp_path / "missing.env", preferences_path=prefs_file)
    assert settings.location_mode == "manual"
    assert settings.user_location == "Chicago, IL 60611"


# ---------------------------------------------------------------------------
# 2. LocationProvider modes: off, manual, manual override
# ---------------------------------------------------------------------------


def test_location_provider_off_mode_never_queries_network(tmp_path: Path) -> None:
    called = False

    def fail_http(url: str, timeout: float) -> dict[str, Any] | None:
        nonlocal called
        called = True
        return None

    settings = _make_settings(tmp_path, LOCATION_MODE="off")
    provider = LocationProvider(settings, http_get_json=fail_http)

    res = provider.get_location(refresh=True)
    assert res["status"] == "disabled"
    assert res["location_mode"] == "off"
    assert provider.format_for_prompt() == ""
    assert called is False


def test_location_provider_manual_and_override(tmp_path: Path) -> None:
    def runner(argv: list[str], stdin: str | None) -> CommandResult:
        if argv[0] == "timedatectl":
            return CommandResult(0, "America/Chicago", "")
        return CommandResult(1, "", "unsupported")

    # Manual mode unconfigured
    settings_empty = _make_settings(tmp_path, LOCATION_MODE="manual", USER_LOCATION="")
    prov_empty = LocationProvider(settings_empty, runner=runner)
    res_empty = prov_empty.get_location()
    assert res_empty["status"] == "unconfigured"
    assert prov_empty.format_for_prompt() == ""

    # Manual mode configured
    settings_manual = _make_settings(tmp_path, LOCATION_MODE="manual", USER_LOCATION="Austin, TX")
    prov_manual = LocationProvider(settings_manual, runner=runner)
    res_manual = prov_manual.get_location()
    assert res_manual["status"] == "ok"
    assert res_manual["location"]["formatted"] == "Austin, TX"
    assert res_manual["location"]["source"] == "manual"
    assert "Austin, TX" in prov_manual.format_for_prompt()

    # Auto mode with non-empty user_location acts as override
    settings_override = _make_settings(tmp_path, LOCATION_MODE="auto", USER_LOCATION="Seattle, WA")
    prov_override = LocationProvider(settings_override, runner=runner)
    res_override = prov_override.get_location()
    assert res_override["status"] == "ok"
    assert res_override["manual_override"] is True
    assert res_override["location"]["formatted"] == "Seattle, WA"


# ---------------------------------------------------------------------------
# 3. GeoClue2 + reverse geocoding + TTL caching
# ---------------------------------------------------------------------------


def test_location_provider_geoclue2_and_reverse_geocode_with_caching(tmp_path: Path) -> None:
    now = [1000.0]
    geoclue_calls = 0

    def runner(argv: list[str], stdin: str | None) -> CommandResult:
        nonlocal geoclue_calls
        if argv[:4] == ["gsettings", "get", "org.gnome.system.location", "enabled"]:
            return CommandResult(0, "true", "")
        if argv[0] == "/usr/bin/python3":
            geoclue_calls += 1
            payload = {
                "latitude": 42.0698,
                "longitude": -87.7878,
                "accuracy": 25000.0,
                "description": "ipf fallback",
            }
            return CommandResult(0, json.dumps(payload), "")
        return CommandResult(1, "", "not mocked")

    def http_get(url: str, timeout: float) -> dict[str, Any] | None:
        if "bigdatacloud.net" in url:
            return {
                "locality": "Glenview",
                "city": "Township of Northfield",
                "principalSubdivision": "Illinois",
                "countryName": "United States of America",
                "countryCode": "US",
                "postcode": "60025",
            }
        return None

    settings = _make_settings(tmp_path, LOCATION_CACHE_TTL_SECONDS=600.0)
    provider = LocationProvider(
        settings,
        runner=runner,
        http_get_json=http_get,
        clock=lambda: now[0],
        system_python="/usr/bin/python3",
    )

    first = provider.get_location()
    assert first["status"] == "ok"
    assert first["cached"] is False
    assert geoclue_calls == 1
    loc = first["location"]
    assert loc["source"] == "geoclue2"
    assert loc["city"] == "Glenview"
    assert loc["region"] == "Illinois"
    assert loc["country_code"] == "US"
    assert loc["postal_code"] == "60025"
    assert loc["formatted"] == "Glenview, Illinois, US 60025"

    # Prompt formatting uses cached value cleanly
    prompt_line = provider.format_for_prompt()
    assert "Glenview, Illinois, US 60025" in prompt_line
    assert "42.0698, -87.7878" in prompt_line
    assert "~25 km" in prompt_line

    # Second call within TTL uses cache
    now[0] = 1200.0
    second = provider.get_location()
    assert second["cached"] is True
    assert geoclue_calls == 1

    # Explicit refresh bypasses cache
    refreshed = provider.get_location(refresh=True)
    assert refreshed["cached"] is False
    assert geoclue_calls == 2

    # Expired TTL re-fetches
    now[0] = 2000.0
    expired = provider.get_location()
    assert expired["cached"] is False
    assert geoclue_calls == 3


# ---------------------------------------------------------------------------
# 4. GNOME privacy toggle + HTTPS IP geolocation fallback + timezone fallback
# ---------------------------------------------------------------------------


def test_gnome_location_disabled_skips_geoclue2_and_uses_ip_without_exposing_ip(tmp_path: Path) -> None:
    geoclue_invoked = False

    def runner(argv: list[str], stdin: str | None) -> CommandResult:
        nonlocal geoclue_invoked
        if argv[:4] == ["gsettings", "get", "org.gnome.system.location", "enabled"]:
            return CommandResult(0, "false", "")
        if argv[0] == "/usr/bin/python3":
            geoclue_invoked = True
            return CommandResult(0, "{}", "")
        return CommandResult(1, "", "")

    def http_get(url: str, timeout: float) -> dict[str, Any] | None:
        if "ipwho.is" in url:
            return {
                "ip": "203.0.113.42",
                "success": True,
                "city": "Rolling Meadows",
                "region": "Illinois",
                "country": "United States",
                "country_code": "US",
                "postal": "60008",
                "latitude": 42.0842,
                "longitude": -88.0131,
                "timezone": {"id": "America/Chicago"},
                "connection": {"isp": "Secret ISP"},
            }
        return None

    settings = _make_settings(tmp_path)
    provider = LocationProvider(
        settings,
        runner=runner,
        http_get_json=http_get,
        system_python="/usr/bin/python3",
    )

    res = provider.get_location()
    assert geoclue_invoked is False
    assert res["status"] == "ok"
    loc = res["location"]
    assert loc["source"] == "ip_geolocation"
    assert loc["city"] == "Rolling Meadows"
    assert loc["region"] == "Illinois"
    assert loc["timezone"] == "America/Chicago"
    # Raw IP address or ISP must never leak into returned dict or prompt
    dumped = json.dumps(res)
    assert "203.0.113.42" not in dumped
    assert "Secret ISP" not in dumped


def test_ip_fallback_chain_and_offline_timezone_fallback(tmp_path: Path) -> None:
    def failing_runner(argv: list[str], stdin: str | None) -> CommandResult:
        return CommandResult(1, "", "unavailable")

    # 1) ipwho.is fails, geojs.io fails, ipinfo.io succeeds
    def ipinfo_only(url: str, timeout: float) -> dict[str, Any] | None:
        if "ipinfo.io" in url:
            return {
                "ip": "198.51.100.5",
                "city": "Chicago",
                "region": "Illinois",
                "country": "US",
                "postal": "60601",
                "loc": "41.8781,-87.6298",
                "timezone": "America/Chicago",
            }
        return None

    prov1 = LocationProvider(
        _make_settings(tmp_path),
        runner=failing_runner,
        http_get_json=ipinfo_only,
        system_python="",
    )
    res1 = prov1.get_location()
    assert res1["location"]["city"] == "Chicago"
    assert res1["location"]["latitude"] == pytest.approx(41.8781, abs=1e-4)
    assert "198.51.100.5" not in json.dumps(res1)

    # 2) Completely offline -> falls back to system timezone
    prov2 = LocationProvider(
        _make_settings(tmp_path),
        runner=failing_runner,
        http_get_json=lambda _url, _t: None,
        system_python="",
    )
    res2 = prov2.get_location()
    assert res2["status"] == "ok"
    assert res2["location"]["source"] == "timezone"


# ---------------------------------------------------------------------------
# 5. LocationPlugin tools & ToolRegistry dispatch
# ---------------------------------------------------------------------------


async def test_location_plugin_tools_read_and_mutate(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)

    def http_get(url: str, timeout: float) -> dict[str, Any] | None:
        if "ipwho.is" in url:
            return {
                "success": True,
                "city": "Schaumburg",
                "region": "Illinois",
                "country": "United States",
                "country_code": "US",
                "latitude": 42.0334,
                "longitude": -88.0834,
                "timezone": {"id": "America/Chicago"},
            }
        return None

    provider = LocationProvider(
        settings,
        runner=lambda argv, _: CommandResult(1, "", ""),
        http_get_json=http_get,
        system_python="",
    )
    reg = ToolRegistry()
    reg.register_plugin(LocationPlugin(provider))

    get_tool = reg.get("get_current_location")
    set_tool = reg.get("set_user_location")
    assert get_tool is not None and get_tool.risk_tier == RiskTier.READ
    assert set_tool is not None and set_tool.risk_tier == RiskTier.SAFE_MUTATE

    # 1. Auto lookup
    auto_res = await reg.dispatch("get_current_location", {})
    assert auto_res["status"] == "ok"
    assert auto_res["location"]["city"] == "Schaumburg"

    # 2. Set manual location -> persisted to preferences.toml
    set_res = await reg.dispatch("set_user_location", {"location": "Boston, MA"})
    assert set_res["status"] == "ok"
    assert set_res["location_mode"] == "manual"
    assert settings.location_mode == "manual"
    assert settings.user_location == "Boston, MA"
    saved = load_preferences(settings.preferences_path)
    assert saved["location_mode"] == "manual"
    assert saved["user_location"] == "Boston, MA"

    # 3. Switch back to auto -> clears user_location and refreshes auto detection
    back_auto = await reg.dispatch("set_user_location", {"mode": "auto"})
    assert back_auto["status"] == "ok"
    assert back_auto["location_mode"] == "auto"
    assert settings.user_location == ""
    assert back_auto["location"]["city"] == "Schaumburg"

    # 4. Turn off location sharing
    off_res = await reg.dispatch("set_user_location", {"mode": "off"})
    assert off_res["status"] == "ok"
    assert settings.location_mode == "off"
    disabled_res = await reg.dispatch("get_current_location", {})
    assert disabled_res["status"] == "disabled"

    # 5. Invalid mode rejected cleanly
    bad_res = await reg.dispatch("set_user_location", {"mode": "gps_only"})
    assert bad_res["status"] == "error"


# ---------------------------------------------------------------------------
# 6. Prompt & GeminiLiveSession & Daemon IPC & CLI integration
# ---------------------------------------------------------------------------


def test_prompt_and_live_session_inject_location_context(tmp_path: Path) -> None:
    prompt = build_system_prompt(
        location_block="User's configured location: Denver, CO (timezone: America/Denver)."
    )
    assert "User's configured location: Denver, CO" in prompt
    assert "get_current_location" in prompt
    assert "set_user_location" in prompt

    settings = _make_settings(tmp_path, LOCATION_MODE="manual", USER_LOCATION="Denver, CO")
    provider = LocationProvider(settings)
    reg = build_default_registry(settings, location_provider=provider)
    assert "get_current_location" in reg.list_names()
    assert "set_user_location" in reg.list_names()

    session = GeminiLiveSession(settings, reg, location_provider=provider)
    cfg = session.build_live_config()
    sys_text = cfg.system_instruction.parts[0].text
    assert "Denver, CO" in sys_text


async def test_daemon_ipc_get_location_and_settings_invalidation(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, LOCATION_MODE="manual", USER_LOCATION="Portland, OR")
    daemon = VoiceAgentDaemon(settings)

    resp = await daemon._handle_ipc_command("get_location", {})
    assert resp["ok"] is True
    assert resp["status"] == "ok"
    assert resp["location"]["formatted"] == "Portland, OR"

    upd = await daemon._handle_ipc_command(
        "update_settings",
        {"updates": {"location_mode": "manual", "user_location": "Miami, FL"}},
    )
    assert upd["ok"] is True
    assert upd["settings"]["user_location"] == "Miami, FL"

    resp2 = await daemon._handle_ipc_command("get_location", {})
    assert resp2["ok"] is True
    assert resp2["location"]["formatted"] == "Miami, FL"


def test_cli_location_set_and_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    prefs_path = tmp_path / "preferences.toml"
    sock_path = tmp_path / "missing.sock"
    monkeypatch.setenv("PREFERENCES_PATH", str(prefs_path))
    monkeypatch.setenv("IPC_SOCKET_PATH", str(sock_path))

    rc = cli(["location", "--set", "Madison, WI", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok"
    assert out["location_mode"] == "manual"
    assert out["location"]["formatted"] == "Madison, WI"

    rc_off = cli(["location", "--mode", "off", "--json"])
    assert rc_off == 0
    out_off = json.loads(capsys.readouterr().out)
    assert out_off["status"] == "disabled"
    assert out_off["location_mode"] == "off"
