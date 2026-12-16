"""Automated unit tests for Slice 3: Google Workspace OAuth2 + Gmail, Calendar, Drive, Docs, Tasks."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from ubuntu_gemini_app.config import Settings
from ubuntu_gemini_app.tools.registry import ToolRegistry
from ubuntu_gemini_app.tools.workspace import (
    GoogleWorkspacePlugin,
    TokenStore,
    WorkspaceAuthError,
    WorkspaceAuthManager,
)


def _mock_exec(return_value: Any) -> MagicMock:
    req = MagicMock()
    req.execute.return_value = return_value
    return req


def _make_workspace_registry(tmp_path: Path, services: dict[str, Any]) -> ToolRegistry:
    settings = Settings(
        _env_file=None,
        GOOGLE_OAUTH_CLIENT_PATH=tmp_path / "client.json",
        GOOGLE_OAUTH_TOKEN_PATH=tmp_path / "token.json",
    )
    store = TokenStore(tmp_path / "token.json", use_keyring=False)
    auth = WorkspaceAuthManager(
        settings,
        token_store=store,
        service_builder=lambda api, ver, _creds: services[api],
    )
    # Bypass real OAuth token validation for unit-tested API wrappers
    auth.get_credentials = lambda: object()  # type: ignore[method-assign]

    reg = ToolRegistry()
    reg.register_plugin(GoogleWorkspacePlugin(settings, auth=auth))
    return reg


def test_token_store_0600_file_fallback_and_missing_auth_message(tmp_path: Path) -> None:
    token_file = tmp_path / "sub" / "token.json"
    store = TokenStore(token_file, use_keyring=False)
    backend = store.save(json.dumps({"token": "abc"}))
    assert backend == "file"
    assert (os.stat(token_file).st_mode & 0o777) == 0o600
    assert json.loads(store.load() or "{}") == {"token": "abc"}

    settings = Settings(
        _env_file=None,
        GOOGLE_OAUTH_CLIENT_PATH=tmp_path / "missing_client.json",
        GOOGLE_OAUTH_TOKEN_PATH=tmp_path / "missing_token.json",
    )
    mgr = WorkspaceAuthManager(
        settings,
        token_store=TokenStore(tmp_path / "missing_token.json", use_keyring=False),
    )
    with pytest.raises(WorkspaceAuthError, match="Desktop app"):
        mgr.get_credentials()


async def test_gmail_read_draft_and_confirmation_gated_send(tmp_path: Path) -> None:
    gmail = MagicMock()
    encoded_body = base64.urlsafe_b64encode(b"Hi there, Tuesday works!").decode("ascii")

    gmail.users().messages().list.return_value = _mock_exec({"messages": [{"id": "m1"}]})
    gmail.users().messages().get.side_effect = [
        _mock_exec(
            {
                "id": "m1",
                "threadId": "t1",
                "snippet": "Tuesday works",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "alex@example.com"},
                        {"name": "Subject", "value": "Tuesday sync"},
                    ]
                },
            }
        ),
        _mock_exec(
            {
                "id": "m1",
                "payload": {
                    "headers": [
                        {"name": "From", "value": "alex@example.com"},
                        {"name": "Subject", "value": "Tuesday sync"},
                    ],
                    "body": {"data": encoded_body},
                },
            }
        ),
    ]
    gmail.users().drafts().create.return_value = _mock_exec({"id": "d1"})
    gmail.users().messages().send.return_value = _mock_exec({"id": "sent_1"})
    gmail.users().drafts().send.return_value = _mock_exec({"id": "sent_draft_1"})

    reg = _make_workspace_registry(tmp_path, {"gmail": gmail})

    # Verify all Workspace declarations build cleanly for google-genai
    decls = reg.to_genai_tools()[0].function_declarations
    assert len(decls) >= 18

    # Search & read run immediately (READ)
    found = await reg.dispatch("gmail_search", {"query": "from:alex"})
    assert found["count"] == 1
    assert found["messages"][0]["subject"] == "Tuesday sync"

    msg = await reg.dispatch("gmail_read", {"message_id": "m1"})
    assert "Tuesday works!" in msg["body"]

    # Draft runs immediately (SAFE_MUTATE)
    draft = await reg.dispatch(
        "gmail_create_draft",
        {"to": "alex@example.com", "subject": "Re: Tuesday sync", "body": "Confirmed."},
    )
    assert draft["status"] == "draft_created"
    assert draft["draft_id"] == "d1"

    # gmail_send MUST block until explicit confirmation!
    staged = await reg.dispatch(
        "gmail_send",
        {"to": "alex@example.com", "subject": "Tuesday sync", "body": "See you at 2pm."},
    )
    assert staged["status"] == "confirmation_required"
    assert "alex@example.com" in staged["summary"]
    gmail.users().messages().send.assert_not_called()

    confirmed = await reg.dispatch("confirm_pending_action", {"token": staged["token"]})
    assert confirmed["status"] == "executed"
    assert confirmed["result"]["message_id"] == "sent_1"
    gmail.users().messages().send.assert_called_once()


async def test_calendar_solo_vs_attendees_and_delete_confirmation(tmp_path: Path) -> None:
    cal = MagicMock()
    cal.events().list.return_value = _mock_exec(
        {
            "items": [
                {
                    "id": "e1",
                    "summary": "Standup",
                    "start": {"dateTime": "2026-12-17T09:00:00Z"},
                    "end": {"dateTime": "2026-12-17T09:30:00Z"},
                }
            ]
        }
    )
    cal.events().insert.return_value = _mock_exec(
        {"id": "e_new", "summary": "Focus Block", "htmlLink": "https://cal/e_new"}
    )
    cal.events().delete.return_value = _mock_exec({})

    reg = _make_workspace_registry(tmp_path, {"calendar": cal})

    events = await reg.dispatch("calendar_list_events", {})
    assert events["events"][0]["summary"] == "Standup"

    # Solo event -> SAFE_MUTATE (executes immediately)
    solo = await reg.dispatch(
        "calendar_create_event",
        {
            "summary": "Focus Block",
            "start": "2026-12-17T10:00:00Z",
            "end": "2026-12-17T11:00:00Z",
        },
    )
    assert solo["status"] == "created"
    assert cal.events().insert.call_count == 1

    # Event with attendees -> CONFIRM_REQUIRED!
    shared = await reg.dispatch(
        "calendar_create_event",
        {
            "summary": "Design Review",
            "start": "2026-12-17T14:00:00Z",
            "end": "2026-12-17T15:00:00Z",
            "attendees": ["alex@example.com"],
        },
    )
    assert shared["status"] == "confirmation_required"
    assert cal.events().insert.call_count == 1  # Not called yet!

    # Delete -> CONFIRM_REQUIRED
    del_staged = await reg.dispatch("calendar_delete_event", {"event_id": "e1"})
    assert del_staged["status"] == "confirmation_required"
    cal.events().delete.assert_not_called()

    del_done = await reg.dispatch("confirm_pending_action", {"token": del_staged["token"]})
    assert del_done["status"] == "executed"
    cal.events().delete.assert_called_once()


async def test_drive_docs_and_tasks_wrappers(tmp_path: Path) -> None:
    drive = MagicMock()
    docs = MagicMock()
    tasks = MagicMock()

    drive.files().list.return_value = _mock_exec(
        {"files": [{"id": "doc1", "name": "Project Notes", "mimeType": "application/vnd.google-apps.document"}]}
    )
    docs.documents().get.return_value = _mock_exec(
        {
            "documentId": "doc1",
            "title": "Project Notes",
            "body": {
                "content": [
                    {
                        "endIndex": 14,
                        "paragraph": {"elements": [{"textRun": {"content": "Hello world!\n"}}]},
                    }
                ]
            },
        }
    )
    docs.documents().create.return_value = _mock_exec({"documentId": "doc2"})
    docs.documents().batchUpdate.return_value = _mock_exec({})

    tasks.tasks().list.return_value = _mock_exec(
        {"items": [{"id": "tk1", "title": "Ship MVP", "status": "needsAction"}]}
    )
    tasks.tasks().insert.return_value = _mock_exec({"id": "tk2", "title": "Buy coffee"})
    tasks.tasks().patch.return_value = _mock_exec({"id": "tk1", "title": "Ship MVP"})

    reg = _make_workspace_registry(
        tmp_path, {"drive": drive, "docs": docs, "tasks": tasks}
    )

    assert (await reg.dispatch("drive_search", {"query": "Project"}))["files"][0]["id"] == "doc1"
    doc = await reg.dispatch("docs_read", {"doc_id": "doc1"})
    assert doc["content"] == "Hello world!\n"

    created = await reg.dispatch("docs_create", {"title": "Scratchpad", "content": "Line 1"})
    assert created["doc_id"] == "doc2"

    appended = await reg.dispatch("docs_append", {"doc_id": "doc1", "text": "Line 2"})
    assert appended["status"] == "appended"

    # Destructive overwrite MUST require confirmation!
    overwrite = await reg.dispatch(
        "docs_replace_all", {"doc_id": "doc1", "content": "Fresh start"}
    )
    assert overwrite["status"] == "confirmation_required"

    # Tasks CRUD
    listed = await reg.dispatch("tasks_list", {})
    assert listed["tasks"][0]["title"] == "Ship MVP"
    added = await reg.dispatch("tasks_add", {"title": "Buy coffee"})
    assert added["task_id"] == "tk2"
    done = await reg.dispatch("tasks_complete", {"task_id": "tk1"})
    assert done["status"] == "completed"
