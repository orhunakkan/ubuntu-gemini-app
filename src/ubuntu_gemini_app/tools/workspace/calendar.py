"""Google Calendar tools with confirmation gating for shared invites and mutations."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition
from ubuntu_gemini_app.tools.workspace.auth import WorkspaceAuthManager


class CalendarTools:
    """Wraps Google Calendar v3 API calls."""

    def __init__(self, auth: WorkspaceAuthManager) -> None:
        self._auth = auth

    def _service(self) -> Any:
        return self._auth.get_service("calendar", "v3")

    def calendar_list_events(
        self,
        time_min: str | None = None,
        time_max: str | None = None,
        max_results: int = 15,
        calendar_id: str = "primary",
    ) -> dict[str, Any]:
        svc = self._service()
        now = datetime.now(timezone.utc)
        t_min = time_min or now.isoformat()
        t_max = time_max or (now + timedelta(days=7)).isoformat()
        resp = (
            svc.events()
            .list(
                calendarId=calendar_id,
                timeMin=t_min,
                timeMax=t_max,
                maxResults=max(1, min(int(max_results), 50)),
                singleEvents=True,
                orderBy="startTime",
            )
            .execute()
        )
        events = []
        for ev in resp.get("items", []) or []:
            events.append(
                {
                    "id": ev.get("id"),
                    "summary": ev.get("summary", "(No title)"),
                    "start": ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date"),
                    "end": ev.get("end", {}).get("dateTime") or ev.get("end", {}).get("date"),
                    "location": ev.get("location"),
                    "attendees": [a.get("email") for a in ev.get("attendees", []) or []],
                }
            )
        return {"status": "ok", "count": len(events), "events": events}

    def calendar_create_event(
        self,
        summary: str,
        start: str,
        end: str,
        attendees: list[str] | None = None,
        description: str = "",
        calendar_id: str = "primary",
    ) -> dict[str, Any]:
        svc = self._service()
        body: dict[str, Any] = {
            "summary": summary,
            "start": {"dateTime": start},
            "end": {"dateTime": end},
        }
        if description:
            body["description"] = description
        if attendees:
            body["attendees"] = [{"email": email} for email in attendees]
        created = svc.events().insert(calendarId=calendar_id, body=body).execute()
        return {
            "status": "created",
            "event_id": created.get("id"),
            "summary": created.get("summary"),
            "html_link": created.get("htmlLink"),
        }

    def calendar_update_event(
        self,
        event_id: str,
        summary: str | None = None,
        start: str | None = None,
        end: str | None = None,
        attendees: list[str] | None = None,
        description: str | None = None,
        calendar_id: str = "primary",
    ) -> dict[str, Any]:
        svc = self._service()
        patch: dict[str, Any] = {}
        if summary is not None:
            patch["summary"] = summary
        if start is not None:
            patch["start"] = {"dateTime": start}
        if end is not None:
            patch["end"] = {"dateTime": end}
        if description is not None:
            patch["description"] = description
        if attendees is not None:
            patch["attendees"] = [{"email": email} for email in attendees]
        updated = (
            svc.events()
            .patch(calendarId=calendar_id, eventId=event_id, body=patch)
            .execute()
        )
        return {
            "status": "updated",
            "event_id": updated.get("id"),
            "summary": updated.get("summary"),
        }

    def calendar_delete_event(
        self, event_id: str, calendar_id: str = "primary"
    ) -> dict[str, Any]:
        svc = self._service()
        svc.events().delete(calendarId=calendar_id, eventId=event_id).execute()
        return {"status": "deleted", "event_id": event_id}

    def get_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="calendar_list_events",
                description="List Google Calendar events between ISO-8601 time_min and time_max.",
                parameters={
                    "type": "object",
                    "properties": {
                        "time_min": {"type": "string", "description": "RFC3339 start timestamp."},
                        "time_max": {"type": "string", "description": "RFC3339 end timestamp."},
                        "max_results": {"type": "integer"},
                        "calendar_id": {"type": "string"},
                    },
                },
                handler=self.calendar_list_events,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="calendar_create_event",
                description=(
                    "Create a Google Calendar event. Solo events run immediately; events with "
                    "attendees require verbal confirmation before sending invites."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "summary": {"type": "string"},
                        "start": {"type": "string", "description": "RFC3339 start timestamp."},
                        "end": {"type": "string", "description": "RFC3339 end timestamp."},
                        "attendees": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional attendee email addresses.",
                        },
                        "description": {"type": "string"},
                        "calendar_id": {"type": "string"},
                    },
                    "required": ["summary", "start", "end"],
                },
                handler=self.calendar_create_event,
                risk_tier=lambda a: (
                    RiskTier.CONFIRM_REQUIRED if a.get("attendees") else RiskTier.SAFE_MUTATE
                ),
                summary_builder=lambda a: (
                    f"Create calendar event '{a.get('summary')}' at {a.get('start')} "
                    f"inviting {', '.join(a.get('attendees') or [])}"
                ),
            ),
            ToolDefinition(
                name="calendar_update_event",
                description="Update an existing Google Calendar event (requires verbal confirmation).",
                parameters={
                    "type": "object",
                    "properties": {
                        "event_id": {"type": "string"},
                        "summary": {"type": "string"},
                        "start": {"type": "string"},
                        "end": {"type": "string"},
                        "attendees": {"type": "array", "items": {"type": "string"}},
                        "description": {"type": "string"},
                        "calendar_id": {"type": "string"},
                    },
                    "required": ["event_id"],
                },
                handler=self.calendar_update_event,
                risk_tier=RiskTier.CONFIRM_REQUIRED,
                summary_builder=lambda a: (
                    f"Update calendar event '{a.get('event_id')}'"
                    + (f" ({a.get('summary')})" if a.get("summary") else "")
                ),
            ),
            ToolDefinition(
                name="calendar_delete_event",
                description="Delete a Google Calendar event by ID (requires verbal confirmation).",
                parameters={
                    "type": "object",
                    "properties": {
                        "event_id": {"type": "string"},
                        "calendar_id": {"type": "string"},
                    },
                    "required": ["event_id"],
                },
                handler=self.calendar_delete_event,
                risk_tier=RiskTier.CONFIRM_REQUIRED,
                summary_builder=lambda a: f"Delete calendar event '{a.get('event_id')}'",
            ),
        ]
