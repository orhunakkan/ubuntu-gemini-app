"""Location awareness for ubuntu-gemini-app: Ubuntu GeoClue2, HTTPS IP fallback, manual override, and tools."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any, Callable
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from ubuntu_gemini_app.config import Settings
from ubuntu_gemini_app.config_store import save_preferences
from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin
from ubuntu_gemini_app.tools.system import CommandResult, CommandRunner, default_command_runner

logger = logging.getLogger(__name__)

_VALID_LOCATION_MODES = frozenset({"auto", "manual", "off"})
_AUTO_RESET_PHRASES = frozenset({"auto", "automatic", "auto-detect", "autodetect", "detect", "clear", "reset"})
_HTTP_USER_AGENT = "ubuntu-gemini-app/0.1 (Ubuntu Desktop Assistant)"

# Tiny helper executed with system /usr/bin/python3 (which has PyGObject + Geoclue 2.0)
_GEOCLUE_HELPER_CODE = (
    "import json, gi\n"
    "gi.require_version('Geoclue', '2.0')\n"
    "from gi.repository import Geoclue\n"
    "simple = Geoclue.Simple.new_sync('ubuntu-gemini-app', Geoclue.AccuracyLevel.EXACT, None)\n"
    "loc = simple.get_location()\n"
    "print(json.dumps({\n"
    "    'latitude': float(loc.get_property('latitude')),\n"
    "    'longitude': float(loc.get_property('longitude')),\n"
    "    'accuracy': float(loc.get_property('accuracy')),\n"
    "    'description': str(loc.get_property('description') or ''),\n"
    "}))\n"
)


HttpJsonFetcher = Callable[[str, float], dict[str, Any] | None]


def default_http_get_json(url: str, timeout: float = 4.0) -> dict[str, Any] | None:
    """Fetch JSON over HTTPS using stdlib urllib with a short timeout."""
    req = Request(url, headers={"User-Agent": _HTTP_USER_AGENT, "Accept": "application/json"})
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read(65536).decode("utf-8", errors="replace")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
        logger.debug("HTTP JSON fetch failed for %s: %s", url, exc)
        return None


def _geoclue_command_runner(argv: list[str], stdin_text: str | None = None) -> CommandResult:
    try:
        proc = subprocess.run(
            argv,
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
        return CommandResult(proc.returncode, proc.stdout.strip(), proc.stderr.strip())
    except FileNotFoundError:
        return CommandResult(127, "", f"Command not found: {argv[0]}")
    except subprocess.TimeoutExpired:
        return CommandResult(124, "", f"Command timed out: {' '.join(argv)}")


def detect_system_timezone(runner: CommandRunner | None = None) -> str:
    """Detect IANA timezone name (e.g. 'America/Chicago') without network I/O."""
    tz_file = Path("/etc/timezone")
    if tz_file.is_file():
        try:
            text = tz_file.read_text(encoding="utf-8").strip()
            if text:
                return text
        except OSError:
            pass

    localtime = Path("/etc/localtime")
    try:
        resolved = str(localtime.resolve())
        marker = "/zoneinfo/"
        if marker in resolved:
            candidate = resolved.split(marker, 1)[1].strip()
            if candidate:
                return candidate
    except OSError:
        pass

    run = runner or default_command_runner
    res = run(["timedatectl", "show", "-p", "Timezone", "--value"], None)
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip().splitlines()[0].strip()

    try:
        from datetime import datetime

        tzinfo = datetime.now().astimezone().tzinfo
        if tzinfo is not None:
            return str(tzinfo)
    except Exception:
        pass
    return ""


def _format_accuracy(accuracy_meters: float | None) -> str:
    if accuracy_meters is None or accuracy_meters <= 0:
        return ""
    if accuracy_meters >= 1000.0:
        return f"~{round(accuracy_meters / 1000.0)} km"
    return f"~{round(accuracy_meters)} m"


@dataclass(slots=True)
class LocationInfo:
    """Structured geographic location with human-readable formatting."""

    city: str = ""
    region: str = ""
    country: str = ""
    country_code: str = ""
    postal_code: str = ""
    latitude: float | None = None
    longitude: float | None = None
    accuracy_meters: float | None = None
    timezone: str = ""
    source: str = "unknown"
    formatted_address: str = ""
    fetched_at: float = 0.0

    @property
    def display_label(self) -> str:
        if self.formatted_address.strip():
            return self.formatted_address.strip()
        parts: list[str] = []
        for item in (self.city, self.region, self.country_code or self.country):
            cleaned = (item or "").strip()
            if cleaned and cleaned not in parts:
                parts.append(cleaned)
        label = ", ".join(parts)
        if self.postal_code.strip():
            label = f"{label} {self.postal_code.strip()}".strip()
        if label:
            return label
        if self.latitude is not None and self.longitude is not None:
            return f"{self.latitude:.4f}, {self.longitude:.4f}"
        if self.timezone.strip():
            return f"Timezone: {self.timezone.strip()}"
        return "Unknown location"

    def to_dict(self) -> dict[str, Any]:
        return {
            "formatted": self.display_label,
            "city": self.city,
            "region": self.region,
            "country": self.country,
            "country_code": self.country_code,
            "postal_code": self.postal_code,
            "latitude": round(self.latitude, 5) if self.latitude is not None else None,
            "longitude": round(self.longitude, 5) if self.longitude is not None else None,
            "accuracy_meters": (
                round(self.accuracy_meters, 1) if self.accuracy_meters is not None else None
            ),
            "timezone": self.timezone,
            "source": self.source,
            "fetched_at": self.fetched_at,
        }

    def format_for_prompt(self) -> str:
        """Concise 1-line summary suitable for injection into the Gemini system prompt."""
        if self.source == "manual":
            tz_part = f" (timezone: {self.timezone})" if self.timezone else ""
            return f"User's configured location: {self.display_label}{tz_part}."

        if self.source == "timezone":
            if self.timezone:
                return (
                    f"User's local timezone: {self.timezone} "
                    "(approximate city/coordinates unavailable right now)."
                )
            return ""

        details: list[str] = []
        if self.latitude is not None and self.longitude is not None:
            details.append(f"coordinates: {self.latitude:.4f}, {self.longitude:.4f}")
        acc = _format_accuracy(self.accuracy_meters)
        if acc:
            details.append(f"accuracy: {acc}")
        if self.timezone:
            details.append(f"timezone: {self.timezone}")
        if self.source:
            details.append(f"source: {self.source}")

        detail_str = f" ({'; '.join(details)})" if details else ""
        return f"User's approximate location: {self.display_label}{detail_str}."


class LocationProvider:
    """Resolves and caches user location via manual config, Ubuntu GeoClue2, or HTTPS IP fallback."""

    def __init__(
        self,
        settings: Settings,
        *,
        runner: CommandRunner | None = None,
        http_get_json: HttpJsonFetcher | None = None,
        clock: Callable[[], float] = time.time,
        system_python: str | None = None,
    ) -> None:
        self.settings = settings
        self._run = runner or _geoclue_command_runner
        self._http_get_json = http_get_json or default_http_get_json
        self._clock = clock
        self._system_python = system_python
        self._lock = threading.Lock()
        self._cached: LocationInfo | None = None
        self._cached_at: float = 0.0

    def invalidate_cache(self) -> None:
        with self._lock:
            self._cached = None
            self._cached_at = 0.0

    def is_cache_fresh(self) -> bool:
        with self._lock:
            if self._cached is None:
                return False
            age = self._clock() - self._cached_at
            return 0.0 <= age < float(self.settings.location_cache_ttl_seconds)

    def _manual_info(self) -> LocationInfo | None:
        manual_text = (self.settings.user_location or "").strip()
        if not manual_text:
            return None
        return LocationInfo(
            formatted_address=manual_text,
            timezone=detect_system_timezone(self._run),
            source="manual",
            fetched_at=self._clock(),
        )

    def get_cached(self) -> LocationInfo | None:
        """Return currently available location with zero network I/O."""
        mode = (self.settings.location_mode or "auto").strip().lower()
        if mode == "off":
            return None
        if mode == "manual":
            return self._manual_info()
        manual = self._manual_info()
        if manual is not None:
            return manual
        with self._lock:
            return self._cached

    def format_for_prompt(self) -> str:
        """Return a fast, non-blocking prompt location block for Live session setup."""
        mode = (self.settings.location_mode or "auto").strip().lower()
        if mode == "off":
            return ""
        cached = self.get_cached()
        if cached is not None:
            return cached.format_for_prompt()
        if mode == "manual":
            return ""
        tz = detect_system_timezone(self._run)
        if tz:
            return LocationInfo(timezone=tz, source="timezone").format_for_prompt()
        return ""

    def _is_gnome_location_enabled(self) -> bool:
        res = self._run(["gsettings", "get", "org.gnome.system.location", "enabled"], None)
        if res.returncode != 0:
            # If gsettings is unavailable (non-GNOME / container), allow GeoClue2 probe to decide.
            return True
        return res.stdout.strip().lower() != "false"

    def _query_geoclue2(self) -> LocationInfo | None:
        if not self._is_gnome_location_enabled():
            logger.info("GNOME Location Services is disabled; skipping GeoClue2 lookup.")
            return None

        py_bin = self._system_python
        if py_bin is None:
            py_bin = shutil.which("python3", path="/usr/bin")
        if not py_bin:
            return None

        res = self._run([py_bin, "-c", _GEOCLUE_HELPER_CODE], None)
        if res.returncode != 0 or not res.stdout.strip():
            logger.debug("GeoClue2 lookup failed (rc=%d): %s", res.returncode, res.stderr)
            return None

        try:
            data = json.loads(res.stdout.splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            return None

        lat = data.get("latitude")
        lon = data.get("longitude")
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            return None
        if not (-90.0 <= float(lat) <= 90.0 and -180.0 <= float(lon) <= 180.0):
            return None

        accuracy = data.get("accuracy")
        acc_val = float(accuracy) if isinstance(accuracy, (int, float)) and accuracy > 0 else None

        info = LocationInfo(
            latitude=float(lat),
            longitude=float(lon),
            accuracy_meters=acc_val,
            timezone=detect_system_timezone(self._run),
            source="geoclue2",
            fetched_at=self._clock(),
        )
        self._enrich_reverse_geocode(info)
        return info

    def _enrich_reverse_geocode(self, info: LocationInfo) -> None:
        if info.latitude is None or info.longitude is None:
            return
        query = urlencode(
            {
                "latitude": f"{info.latitude:.5f}",
                "longitude": f"{info.longitude:.5f}",
                "localityLanguage": "en",
            }
        )
        url = f"https://api.bigdatacloud.net/data/reverse-geocode-client?{query}"
        data = self._http_get_json(url, 4.0)
        if not data:
            return
        # Prefer `locality` (e.g. 'Glenview') over township-style `city` when both exist.
        locality = str(data.get("locality") or "").strip()
        city = str(data.get("city") or "").strip()
        info.city = locality or city
        info.region = str(data.get("principalSubdivision") or "").strip()
        info.country = str(data.get("countryName") or "").strip()
        info.country_code = str(data.get("countryCode") or "").strip()
        info.postal_code = str(data.get("postcode") or "").strip()

    def _query_ip_geolocation(self) -> LocationInfo | None:
        """Query HTTPS IP geolocation providers as fallback; never retains IP or ISP fields."""
        now = self._clock()
        local_tz = detect_system_timezone(self._run)

        # 1. ipwho.is (HTTPS, structured JSON)
        data = self._http_get_json("https://ipwho.is/", 4.0)
        if data and data.get("success") is not False and (data.get("city") or data.get("region")):
            tz_obj = data.get("timezone")
            tz_id = str(tz_obj.get("id") or "") if isinstance(tz_obj, dict) else ""
            lat = data.get("latitude")
            lon = data.get("longitude")
            return LocationInfo(
                city=str(data.get("city") or "").strip(),
                region=str(data.get("region") or "").strip(),
                country=str(data.get("country") or "").strip(),
                country_code=str(data.get("country_code") or "").strip(),
                postal_code=str(data.get("postal") or "").strip(),
                latitude=float(lat) if isinstance(lat, (int, float)) else None,
                longitude=float(lon) if isinstance(lon, (int, float)) else None,
                timezone=tz_id or local_tz,
                source="ip_geolocation",
                fetched_at=now,
            )

        # 2. get.geojs.io (HTTPS)
        data = self._http_get_json("https://get.geojs.io/v1/ip/geo.json", 4.0)
        if data and (data.get("city") or data.get("region")):
            lat_val: float | None = None
            lon_val: float | None = None
            try:
                if data.get("latitude") is not None:
                    lat_val = float(data["latitude"])
                if data.get("longitude") is not None:
                    lon_val = float(data["longitude"])
            except (TypeError, ValueError):
                lat_val = lon_val = None
            acc_km = data.get("accuracy")
            acc_m = (
                float(acc_km) * 1000.0
                if isinstance(acc_km, (int, float)) and acc_km > 0
                else None
            )
            return LocationInfo(
                city=str(data.get("city") or "").strip(),
                region=str(data.get("region") or "").strip(),
                country=str(data.get("country") or "").strip(),
                country_code=str(data.get("country_code") or "").strip(),
                latitude=lat_val,
                longitude=lon_val,
                accuracy_meters=acc_m,
                timezone=str(data.get("timezone") or "").strip() or local_tz,
                source="ip_geolocation",
                fetched_at=now,
            )

        # 3. ipinfo.io (HTTPS)
        data = self._http_get_json("https://ipinfo.io/json", 4.0)
        if data and (data.get("city") or data.get("region")):
            lat_val = None
            lon_val = None
            loc_str = str(data.get("loc") or "")
            if "," in loc_str:
                try:
                    p_lat, p_lon = loc_str.split(",", 1)
                    lat_val = float(p_lat.strip())
                    lon_val = float(p_lon.strip())
                except ValueError:
                    lat_val = lon_val = None
            return LocationInfo(
                city=str(data.get("city") or "").strip(),
                region=str(data.get("region") or "").strip(),
                country_code=str(data.get("country") or "").strip(),
                postal_code=str(data.get("postal") or "").strip(),
                latitude=lat_val,
                longitude=lon_val,
                timezone=str(data.get("timezone") or "").strip() or local_tz,
                source="ip_geolocation",
                fetched_at=now,
            )

        return None

    def get_location(self, *, refresh: bool = False) -> dict[str, Any]:
        """Resolve location according to location_mode, using TTL cache for auto detection."""
        mode = (self.settings.location_mode or "auto").strip().lower()
        if mode == "off":
            return {
                "status": "disabled",
                "location_mode": "off",
                "message": (
                    "Location sharing is disabled. Set location_mode to 'auto' or 'manual' "
                    "to enable location-aware answers."
                ),
            }

        if mode == "manual":
            manual = self._manual_info()
            if manual is None:
                return {
                    "status": "unconfigured",
                    "location_mode": "manual",
                    "timezone": detect_system_timezone(self._run),
                    "message": "Location mode is 'manual', but no user_location is configured yet.",
                }
            return {
                "status": "ok",
                "location_mode": "manual",
                "cached": False,
                "location": manual.to_dict(),
            }

        # Auto mode: honor explicit user_location override if non-empty
        manual = self._manual_info()
        if manual is not None:
            return {
                "status": "ok",
                "location_mode": "auto",
                "manual_override": True,
                "cached": False,
                "location": manual.to_dict(),
            }

        if not refresh and self.is_cache_fresh():
            with self._lock:
                cached = self._cached
            if cached is not None:
                return {
                    "status": "ok",
                    "location_mode": "auto",
                    "cached": True,
                    "location": cached.to_dict(),
                }

        detected = self._query_geoclue2()
        if detected is None:
            detected = self._query_ip_geolocation()
        if detected is None:
            tz = detect_system_timezone(self._run)
            detected = LocationInfo(
                timezone=tz,
                source="timezone",
                fetched_at=self._clock(),
            )

        with self._lock:
            self._cached = detected
            self._cached_at = self._clock()

        return {
            "status": "ok",
            "location_mode": "auto",
            "cached": False,
            "location": detected.to_dict(),
        }

    async def aget_location(self, *, refresh: bool = False) -> dict[str, Any]:
        """Async wrapper around get_location() so it never blocks the asyncio event loop."""
        return await asyncio.to_thread(self.get_location, refresh=refresh)


class LocationPlugin(ToolPlugin):
    """Exposes current location lookup and runtime location settings to Gemini Live."""

    name = "location"

    def __init__(
        self,
        provider: LocationProvider,
        *,
        on_settings_updated: Callable[[dict[str, Any], bool], dict[str, Any] | None] | None = None,
    ) -> None:
        self.provider = provider
        self._on_settings_updated = on_settings_updated

    def _persist_updates(self, updates: dict[str, Any]) -> None:
        if self._on_settings_updated is not None:
            self._on_settings_updated(updates, False)
            return
        saved = save_preferences(self.provider.settings.preferences_path, updates)
        for key in updates:
            if key in saved:
                setattr(self.provider.settings, key, saved[key])
        self.provider.invalidate_cache()

    async def get_current_location(self, refresh: bool = False) -> dict[str, Any]:
        return await self.provider.aget_location(refresh=bool(refresh))

    async def set_user_location(
        self,
        location: str = "",
        mode: str | None = None,
    ) -> dict[str, Any]:
        cleaned_loc = (location or "").strip()
        cleaned_mode = (mode or "").strip().lower() if mode is not None else ""

        if cleaned_mode and cleaned_mode not in _VALID_LOCATION_MODES:
            return {
                "status": "error",
                "error": (
                    f"Invalid location mode '{mode}'. "
                    "Choose one of: auto, manual, off."
                ),
            }

        if cleaned_mode == "off":
            try:
                self._persist_updates({"location_mode": "off"})
            except ValueError as exc:
                return {"status": "error", "error": str(exc)}
            self.provider.invalidate_cache()
            return {
                "status": "ok",
                "location_mode": "off",
                "summary": "Location sharing turned off.",
            }

        if cleaned_mode == "auto" or (
            not cleaned_mode and cleaned_loc.lower() in _AUTO_RESET_PHRASES
        ):
            try:
                self._persist_updates({"location_mode": "auto", "user_location": ""})
            except ValueError as exc:
                return {"status": "error", "error": str(exc)}
            self.provider.invalidate_cache()
            detected = await self.provider.aget_location(refresh=True)
            loc_dict = detected.get("location") or {}
            label = loc_dict.get("formatted") or "unknown location"
            return {
                "status": "ok",
                "location_mode": "auto",
                "user_location": "",
                "location": loc_dict,
                "summary": f"Switched to automatic location detection ({label}).",
            }

        if not cleaned_loc:
            return {
                "status": "error",
                "error": (
                    "Provide a location name (e.g. 'Chicago, IL'), or set mode='auto' or mode='off'."
                ),
            }

        try:
            self._persist_updates({"location_mode": "manual", "user_location": cleaned_loc})
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}
        self.provider.invalidate_cache()
        current = await self.provider.aget_location(refresh=False)
        return {
            "status": "ok",
            "location_mode": "manual",
            "user_location": cleaned_loc,
            "location": current.get("location"),
            "summary": f"Saved manual location: {cleaned_loc}.",
        }

    def get_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="get_current_location",
                description=(
                    "Get the user's current location (city, region, country, coordinates, and timezone) "
                    "from manual settings, Ubuntu GeoClue2, or IP geolocation. Pass refresh=true when "
                    "the user asks to re-detect or check where they are right now."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "refresh": {
                            "type": "boolean",
                            "description": "If true, bypass cache and re-detect live location (default false).",
                        }
                    },
                },
                handler=self.get_current_location,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="set_user_location",
                description=(
                    "Set or update the user's saved location (e.g. 'Chicago, IL'), switch back to "
                    "automatic location detection (mode='auto'), or turn location sharing off (mode='off')."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "location": {
                            "type": "string",
                            "description": (
                                "Manual location string (e.g. 'Austin, Texas' or 'Chicago, IL 60611'). "
                                "Leave empty when setting mode='auto' or mode='off'."
                            ),
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["auto", "manual", "off"],
                            "description": "Optional location mode: 'manual', 'auto', or 'off'.",
                        },
                    },
                },
                handler=self.set_user_location,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
        ]
