"""Proactive spoken announcements, persistent reminders, and Google Calendar meeting heads-up."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import secrets
import tempfile
import time
from typing import Any, Awaitable, Callable

from google import genai
from google.genai import types

from ubuntu_gemini_app.audio.chime import ChimeKind, synthesize_chime
from ubuntu_gemini_app.config import Settings
from ubuntu_gemini_app.live.session import AudioStreamLike, GeminiLiveSession
from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin
from ubuntu_gemini_app.tools.system import CommandRunner, default_command_runner

logger = logging.getLogger(__name__)


def _parse_iso_datetime(value: str) -> datetime:
    """Parse an ISO-8601 datetime string, attaching local timezone when naive."""
    cleaned = (value or "").strip()
    if not cleaned:
        raise ValueError("ISO-8601 datetime string cannot be empty.")
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        local_tz = datetime.now().astimezone().tzinfo
        dt = dt.replace(tzinfo=local_tz)
    return dt


class ReminderStore:
    """JSON-backed persistent reminders store with atomic 0600 writes."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path).expanduser()

    def _load(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed reading reminders file %s: %s", self.path, exc)
            return []
        if not isinstance(raw, list):
            return []
        return [dict(item) for item in raw if isinstance(item, dict) and item.get("id")]

    def _save(self, items: list[dict[str, Any]]) -> None:
        parent = self.path.parent
        parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(parent, 0o700)

        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.",
            suffix=".tmp",
            dir=str(parent),
        )
        tmp_path = Path(tmp_name)
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(items, fh, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

    def add(self, message: str, due_at: float) -> dict[str, Any]:
        """Add a persistent reminder due at Unix timestamp `due_at`."""
        cleaned = (message or "").strip()
        if not cleaned:
            raise ValueError("Reminder message cannot be empty.")
        due_ts = float(due_at)
        item: dict[str, Any] = {
            "id": f"rem_{secrets.token_hex(3)}",
            "message": cleaned,
            "due_at": due_ts,
            "created_at": time.time(),
            "fired": False,
        }
        items = self._load()
        items.append(item)
        self._save(items)
        return dict(item)

    def list_pending(self) -> list[dict[str, Any]]:
        """Return all unfired reminders sorted by earliest due_at."""
        items = [item for item in self._load() if not item.get("fired", False)]
        items.sort(key=lambda r: float(r.get("due_at", 0.0)))
        return items

    def cancel(self, reminder_id_or_latest: str | None = None) -> dict[str, Any]:
        """Cancel a pending reminder by ID or cancel the latest added pending reminder."""
        items = self._load()
        pending_indices = [
            idx for idx, item in enumerate(items) if not item.get("fired", False)
        ]
        if not pending_indices:
            return {"status": "noop", "message": "No pending reminders."}

        target_idx: int | None = None
        if not reminder_id_or_latest:
            target_idx = pending_indices[-1]
        else:
            needle = reminder_id_or_latest.strip()
            for idx in pending_indices:
                if str(items[idx].get("id")) == needle:
                    target_idx = idx
                    break
            if target_idx is None:
                return {
                    "status": "error",
                    "error": f"Reminder '{reminder_id_or_latest}' not found.",
                }

        removed = items.pop(target_idx)
        self._save(items)
        return {
            "status": "cancelled",
            "reminder_id": removed["id"],
            "message": removed["message"],
        }

    def pop_due(self, now: float | None = None) -> list[dict[str, Any]]:
        """Atomically mark and return all unfired reminders with due_at <= now."""
        current = time.time() if now is None else float(now)
        items = self._load()
        due: list[dict[str, Any]] = []
        changed = False
        for item in items:
            if not item.get("fired", False) and float(item.get("due_at", 0.0)) <= current:
                item["fired"] = True
                due.append(dict(item))
                changed = True
        if changed:
            self._save(items)
        due.sort(key=lambda r: float(r.get("due_at", 0.0)))
        return due


class ProactiveAnnouncementManager:
    """Delivers desktop notifications, active-session alerts, and short-lived spoken alerts."""

    def __init__(
        self,
        settings: Settings,
        *,
        audio: AudioStreamLike | None = None,
        get_audio: Callable[[], AudioStreamLike | None] | None = None,
        get_active_session: Callable[[], GeminiLiveSession | None] | None = None,
        runner: CommandRunner | None = None,
        client_factory: Callable[[str], Any] | None = None,
        reminder_store: ReminderStore | None = None,
        calendar_fetcher: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self._audio = audio
        self._get_audio = get_audio
        self._get_active_session = get_active_session
        self._run = runner or default_command_runner
        self._client_factory = client_factory or self._default_client_factory
        self.reminder_store = reminder_store or ReminderStore(settings.reminders_path)
        self._calendar_fetcher = calendar_fetcher
        self._clock = clock
        self._speak_lock = asyncio.Lock()
        self._announced_events: set[tuple[str, str]] = set()

    @staticmethod
    def _default_client_factory(api_key: str) -> genai.Client:
        # IMPORTANT: google-genai >= 3.0 defaults to v1; Live API requires v1beta.
        return genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})

    def _resolve_audio(self) -> AudioStreamLike | None:
        if self._audio is not None:
            return self._audio
        if self._get_audio is not None:
            return self._get_audio()
        return None

    def is_dnd_enabled(self) -> bool:
        """Return True if GNOME Do Not Disturb is active (`show-banners == 'false'`)."""
        res = self._run(
            ["gsettings", "get", "org.gnome.desktop.notifications", "show-banners"],
            None,
        )
        if res.returncode != 0:
            return False
        return res.stdout.strip().strip("'\"").lower() == "false"

    async def announce(
        self,
        title: str,
        message: str,
        *,
        urgency: str = "normal",
    ) -> dict[str, Any]:
        """Deliver an alert via desktop notification + active session or short-lived Live TTS."""
        # 1. Always send desktop notification
        self._run(
            [
                "notify-send",
                "--app-name=Gemini Voice Agent",
                f"--urgency={urgency}",
                title,
                message,
            ],
            None,
        )

        # 2. If a GeminiLiveSession is currently active, inject instead of opening a 2nd WebSocket
        active_session = self._get_active_session() if self._get_active_session else None
        if active_session is not None:
            try:
                injected = await active_session.inject_system_alert(f"{title}: {message}")
                if injected is not False:
                    return {
                        "status": "ok",
                        "delivered": "active_session",
                        "title": title,
                        "message": message,
                    }
            except Exception as exc:
                logger.warning("Failed injecting alert into active Live session: %s", exc)

        # 3. Respect proactive_spoken_alerts, mute state, and GNOME Do Not Disturb
        audio = self._resolve_audio()
        is_muted = bool(getattr(audio, "muted", False)) if audio is not None else False
        if (
            not self.settings.proactive_spoken_alerts
            or is_muted
            or (self.settings.proactive_respect_dnd and self.is_dnd_enabled())
        ):
            return {
                "status": "ok",
                "delivered": "notification_only",
                "title": title,
                "message": message,
            }

        # 4. Play reminder chime and speak via short-lived gemini-4-live WebSocket
        async with self._speak_lock:
            if audio is not None:
                with contextlib.suppress(Exception):
                    await audio.write_audio(
                        synthesize_chime(ChimeKind.REMINDER, self.settings.output_sample_rate)
                    )
            try:
                pcm = await self._speak_once(message, audio=audio, timeout=10.0)
                if pcm:
                    return {
                        "status": "ok",
                        "delivered": "spoken",
                        "bytes": len(pcm),
                        "title": title,
                        "message": message,
                    }
            except Exception as exc:
                logger.warning("Proactive spoken alert failed (falling back to chime+notify): %s", exc)
            return {
                "status": "ok",
                "delivered": "chime_and_notification",
                "title": title,
                "message": message,
            }

    async def _speak_once(
        self,
        message: str,
        *,
        audio: AudioStreamLike | None = None,
        timeout: float = 10.0,
    ) -> bytes:
        """Open a short-lived gemini-4-live WebSocket, speak one brief alert, and close cleanly."""
        target_audio = audio if audio is not None else self._resolve_audio()
        api_key = self.settings.ensure_api_key()
        client = self._client_factory(api_key)

        config_kwargs: dict[str, Any] = {
            "response_modalities": [types.Modality.AUDIO],
        }
        if self.settings.gemini_live_voice:
            config_kwargs["speech_config"] = types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=self.settings.gemini_live_voice
                    )
                )
            )
        config = types.LiveConnectConfig(**config_kwargs)

        async def _run_turn() -> bytes:
            chunks: list[bytes] = []
            saw_activity = False
            async with client.aio.live.connect(
                model=self.settings.gemini_live_model,
                config=config,
            ) as live_session:
                prompt = (
                    "Speak this brief desktop alert clearly and concisely in one sentence, "
                    f"with no extra preamble: {message}"
                )
                await live_session.send_realtime_input(text=prompt)
                async for server_msg in live_session.receive():
                    sc = getattr(server_msg, "server_content", None)
                    if sc is None:
                        continue
                    model_turn = getattr(sc, "model_turn", None)
                    if model_turn and getattr(model_turn, "parts", None):
                        for part in model_turn.parts:
                            inline = getattr(part, "inline_data", None)
                            if inline and getattr(inline, "data", None):
                                data = bytes(inline.data)
                                chunks.append(data)
                                saw_activity = True
                                if target_audio is not None:
                                    await target_audio.write_audio(data)

                    interaction_status = getattr(sc, "interaction_status", None)
                    turn_complete = getattr(sc, "turn_complete", None)
                    status_str = ""
                    if interaction_status is not None:
                        status_str = (
                            interaction_status.name
                            if hasattr(interaction_status, "name")
                            else str(interaction_status)
                        )
                    if status_str == "IN_PROGRESS":
                        saw_activity = True
                    if turn_complete is True or (status_str == "IDLE" and saw_activity):
                        break
            return b"".join(chunks)

        return await asyncio.wait_for(_run_turn(), timeout=timeout)

    def _fetch_upcoming_calendar_events_sync(self) -> list[dict[str, Any]]:
        from ubuntu_gemini_app.tools.workspace.auth import WorkspaceAuthManager
        from ubuntu_gemini_app.tools.workspace.calendar import CalendarTools

        auth = WorkspaceAuthManager(self.settings)
        if not auth.status().get("token_present"):
            return []
        now_dt = datetime.fromtimestamp(self._clock(), tz=timezone.utc)
        horizon = now_dt + timedelta(minutes=self.settings.calendar_alert_lead_minutes + 1)
        resp = CalendarTools(auth).calendar_list_events(
            time_min=now_dt.isoformat(),
            time_max=horizon.isoformat(),
            max_results=10,
        )
        events = resp.get("events", []) if isinstance(resp, dict) else []
        return list(events) if isinstance(events, list) else []

    async def check_due_reminders(self) -> list[dict[str, Any]]:
        """Fire all due reminders from ReminderStore once."""
        due = self.reminder_store.pop_due(self._clock())
        results: list[dict[str, Any]] = []
        for rem in due:
            res = await self.announce("Reminder", str(rem["message"]))
            results.append(res)
        return results

    async def check_upcoming_calendar_events(self) -> list[dict[str, Any]]:
        """Poll upcoming Google Calendar events and announce deduplicated meeting heads-ups."""
        if not self.settings.proactive_calendar_alerts:
            return []
        try:
            if self._calendar_fetcher is not None:
                events = await self._calendar_fetcher()
            else:
                events = await asyncio.to_thread(self._fetch_upcoming_calendar_events_sync)
        except Exception as exc:
            logger.warning("Proactive calendar poll failed: %s", exc)
            return []

        now_ts = self._clock()
        max_lead_seconds = (self.settings.calendar_alert_lead_minutes + 1) * 60.0
        delivered: list[dict[str, Any]] = []

        for ev in events or []:
            if not isinstance(ev, dict):
                continue
            start_str = str(ev.get("start") or "").strip()
            # Ignore all-day events (YYYY-MM-DD without 'T')
            if not start_str or "T" not in start_str:
                continue
            try:
                start_dt = _parse_iso_datetime(start_str)
            except ValueError:
                continue

            delta_seconds = start_dt.timestamp() - now_ts
            if delta_seconds < 0 or delta_seconds > max_lead_seconds:
                continue

            dedup_key = (str(ev.get("id") or ""), start_str)
            if dedup_key in self._announced_events:
                continue

            self._announced_events.add(dedup_key)
            mins = max(1, int(round(delta_seconds / 60.0)))
            summary = str(ev.get("summary") or "Untitled meeting").strip()
            msg = f"Upcoming meeting in {mins} minutes: {summary}"
            res = await self.announce("Upcoming Meeting", msg)
            delivered.append(res)

        return delivered

    async def _reminder_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await self.check_due_reminders()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Reminder polling loop error: %s", exc)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                continue

    async def _calendar_loop(self, stop_event: asyncio.Event) -> None:
        interval = float(self.settings.calendar_poll_interval_seconds)
        while not stop_event.is_set():
            try:
                await self.check_upcoming_calendar_events()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Calendar polling loop error: %s", exc)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def run_background_loops(self, stop_event: asyncio.Event) -> None:
        """Run reminder (every 2s) and calendar heads-up polling loops until stop_event is set."""
        await asyncio.gather(
            self._reminder_loop(stop_event),
            self._calendar_loop(stop_event),
        )


class RemindersPlugin(ToolPlugin):
    """Exposes persistent spoken reminder tools (`set_reminder`, `list_reminders`, `cancel_reminder`)."""

    name = "reminders"

    def __init__(
        self,
        store: ReminderStore,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self._clock = clock

    def set_reminder(
        self,
        message: str,
        in_minutes: float | None = None,
        at_iso: str | None = None,
    ) -> dict[str, Any]:
        cleaned = (message or "").strip()
        if not cleaned:
            return {"status": "error", "error": "Reminder message cannot be empty."}
        now = self._clock()
        due_at: float | None = None

        if in_minutes is not None:
            try:
                mins = float(in_minutes)
            except (TypeError, ValueError):
                return {"status": "error", "error": f"Invalid in_minutes value: {in_minutes!r}"}
            if mins <= 0:
                return {"status": "error", "error": "in_minutes must be greater than 0."}
            due_at = now + mins * 60.0
        elif at_iso is not None:
            try:
                dt = _parse_iso_datetime(at_iso)
            except ValueError as exc:
                return {"status": "error", "error": f"Invalid ISO-8601 timestamp '{at_iso}': {exc}"}
            due_at = dt.timestamp()
            if due_at <= now - 1.0:
                return {"status": "error", "error": "Reminder time must be in the future."}
        else:
            return {
                "status": "error",
                "error": "Provide either 'in_minutes' (relative) or 'at_iso' (ISO-8601 datetime).",
            }

        item = self.store.add(cleaned, due_at)
        due_iso = datetime.fromtimestamp(item["due_at"]).astimezone().isoformat()
        return {
            "status": "ok",
            "reminder_id": item["id"],
            "message": item["message"],
            "due_at": item["due_at"],
            "due_iso": due_iso,
        }

    def list_reminders(self) -> dict[str, Any]:
        now = self._clock()
        items = []
        for rem in self.store.list_pending():
            due_ts = float(rem["due_at"])
            items.append(
                {
                    "id": rem["id"],
                    "message": rem["message"],
                    "due_at": due_ts,
                    "due_iso": datetime.fromtimestamp(due_ts).astimezone().isoformat(),
                    "remaining_seconds": max(0, int(round(due_ts - now))),
                }
            )
        return {"status": "ok", "count": len(items), "reminders": items}

    def cancel_reminder(self, reminder_id: str | None = None) -> dict[str, Any]:
        return self.store.cancel(reminder_id)

    def get_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="set_reminder",
                description=(
                    "Schedule a persistent reminder that survives restarts and speaks aloud when due. "
                    "Pass either relative `in_minutes` (e.g. 15) or an ISO-8601 `at_iso` datetime."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "message": {
                            "type": "string",
                            "description": "What to remind the user about.",
                        },
                        "in_minutes": {
                            "type": "number",
                            "description": "Minutes from now until the reminder fires (e.g. 15 or 0.5).",
                        },
                        "at_iso": {
                            "type": "string",
                            "description": "ISO-8601 local or UTC datetime (e.g. '2026-12-17T15:30:00').",
                        },
                    },
                    "required": ["message"],
                },
                handler=self.set_reminder,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="list_reminders",
                description="List all pending persistent reminders and when they are due.",
                parameters={"type": "object", "properties": {}},
                handler=self.list_reminders,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="cancel_reminder",
                description="Cancel a pending reminder by reminder_id (or the latest reminder if omitted).",
                parameters={
                    "type": "object",
                    "properties": {
                        "reminder_id": {
                            "type": "string",
                            "description": "Optional reminder ID (e.g. 'rem_a1b2c3').",
                        }
                    },
                },
                handler=self.cancel_reminder,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
        ]
