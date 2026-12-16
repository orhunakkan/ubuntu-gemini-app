"""Gmail tools: search, read, draft, and confirmation-gated send."""

from __future__ import annotations

import base64
from email.message import EmailMessage
from typing import Any

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition
from ubuntu_gemini_app.tools.workspace.auth import WorkspaceAuthManager


def _decode_b64url(data: str) -> str:
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")


def _extract_body(payload: dict[str, Any]) -> str:
    body = payload.get("body", {})
    if body.get("data"):
        return _decode_b64url(body["data"])
    for part in payload.get("parts", []) or []:
        mime = part.get("mimeType", "")
        if mime == "text/plain" and part.get("body", {}).get("data"):
            return _decode_b64url(part["body"]["data"])
    for part in payload.get("parts", []) or []:
        nested = _extract_body(part)
        if nested:
            return nested
    return ""


def _build_raw_mime(to: str, subject: str, body: str) -> str:
    msg = EmailMessage()
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    return base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")


def _headers_map(headers: list[dict[str, str]]) -> dict[str, str]:
    return {h.get("name", "").lower(): h.get("value", "") for h in headers}


class GmailTools:
    """Wraps Gmail v1 API calls behind clean safety-tiered tool definitions."""

    def __init__(self, auth: WorkspaceAuthManager) -> None:
        self._auth = auth

    def _service(self) -> Any:
        return self._auth.get_service("gmail", "v1")

    def gmail_search(self, query: str = "", max_results: int = 10) -> dict[str, Any]:
        svc = self._service()
        cap = max(1, min(int(max_results), 25))
        listing = (
            svc.users()
            .messages()
            .list(userId="me", q=query, maxResults=cap)
            .execute()
        )
        items = listing.get("messages", []) or []
        results = []
        for item in items:
            msg = (
                svc.users()
                .messages()
                .get(
                    userId="me",
                    id=item["id"],
                    format="metadata",
                    metadataHeaders=["From", "To", "Subject", "Date"],
                )
                .execute()
            )
            hdrs = _headers_map(msg.get("payload", {}).get("headers", []))
            results.append(
                {
                    "id": msg["id"],
                    "thread_id": msg.get("threadId"),
                    "from": hdrs.get("from", ""),
                    "to": hdrs.get("to", ""),
                    "subject": hdrs.get("subject", ""),
                    "date": hdrs.get("date", ""),
                    "snippet": msg.get("snippet", ""),
                }
            )
        return {"status": "ok", "count": len(results), "messages": results}

    def gmail_read(self, message_id: str, max_chars: int = 6000) -> dict[str, Any]:
        svc = self._service()
        msg = (
            svc.users()
            .messages()
            .get(userId="me", id=message_id, format="full")
            .execute()
        )
        payload = msg.get("payload", {})
        hdrs = _headers_map(payload.get("headers", []))
        body_text = _extract_body(payload)
        return {
            "status": "ok",
            "id": msg["id"],
            "from": hdrs.get("from", ""),
            "to": hdrs.get("to", ""),
            "subject": hdrs.get("subject", ""),
            "date": hdrs.get("date", ""),
            "body": body_text[:max_chars],
            "truncated": len(body_text) > max_chars,
        }

    def gmail_create_draft(self, to: str, subject: str, body: str) -> dict[str, Any]:
        svc = self._service()
        raw = _build_raw_mime(to, subject, body)
        draft = (
            svc.users()
            .drafts()
            .create(userId="me", body={"message": {"raw": raw}})
            .execute()
        )
        return {
            "status": "draft_created",
            "draft_id": draft["id"],
            "to": to,
            "subject": subject,
        }

    def gmail_send(self, to: str, subject: str, body: str) -> dict[str, Any]:
        svc = self._service()
        raw = _build_raw_mime(to, subject, body)
        sent = svc.users().messages().send(userId="me", body={"raw": raw}).execute()
        return {
            "status": "sent",
            "message_id": sent["id"],
            "to": to,
            "subject": subject,
        }

    def gmail_send_draft(self, draft_id: str) -> dict[str, Any]:
        svc = self._service()
        sent = (
            svc.users()
            .drafts()
            .send(userId="me", body={"id": draft_id})
            .execute()
        )
        return {"status": "sent", "draft_id": draft_id, "message_id": sent.get("id")}

    def get_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="gmail_search",
                description="Search Gmail messages using standard Gmail query syntax (e.g. 'is:unread', 'from:alex').",
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "max_results": {"type": "integer", "minimum": 1, "maximum": 25},
                    },
                },
                handler=self.gmail_search,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="gmail_read",
                description="Read the full text content of a specific Gmail message by ID.",
                parameters={
                    "type": "object",
                    "properties": {
                        "message_id": {"type": "string"},
                        "max_chars": {"type": "integer"},
                    },
                    "required": ["message_id"],
                },
                handler=self.gmail_read,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="gmail_create_draft",
                description="Save a Gmail draft without sending it.",
                parameters={
                    "type": "object",
                    "properties": {
                        "to": {"type": "string"},
                        "subject": {"type": "string"},
                        "body": {"type": "string"},
                    },
                    "required": ["to", "subject", "body"],
                },
                handler=self.gmail_create_draft,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="gmail_send",
                description="Send an email via Gmail (external action — requires verbal confirmation).",
                parameters={
                    "type": "object",
                    "properties": {
                        "to": {"type": "string"},
                        "subject": {"type": "string"},
                        "body": {"type": "string"},
                    },
                    "required": ["to", "subject", "body"],
                },
                handler=self.gmail_send,
                risk_tier=RiskTier.CONFIRM_REQUIRED,
                summary_builder=lambda a: (
                    f"Send email to {a.get('to')} with subject '{a.get('subject')}'"
                ),
            ),
            ToolDefinition(
                name="gmail_send_draft",
                description="Send an existing Gmail draft by draft_id (requires verbal confirmation).",
                parameters={
                    "type": "object",
                    "properties": {"draft_id": {"type": "string"}},
                    "required": ["draft_id"],
                },
                handler=self.gmail_send_draft,
                risk_tier=RiskTier.CONFIRM_REQUIRED,
                summary_builder=lambda a: f"Send Gmail draft '{a.get('draft_id')}'",
            ),
        ]
