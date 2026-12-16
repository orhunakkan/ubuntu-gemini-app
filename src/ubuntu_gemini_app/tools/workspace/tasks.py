"""Google Tasks tools: list, add, and complete."""

from __future__ import annotations

from typing import Any

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition
from ubuntu_gemini_app.tools.workspace.auth import WorkspaceAuthManager


class TasksTools:
    """Wraps Google Tasks v1 API calls."""

    def __init__(self, auth: WorkspaceAuthManager) -> None:
        self._auth = auth

    def _service(self) -> Any:
        return self._auth.get_service("tasks", "v1")

    def tasks_list(
        self, tasklist_id: str = "@default", show_completed: bool = False
    ) -> dict[str, Any]:
        svc = self._service()
        resp = (
            svc.tasks()
            .list(tasklist=tasklist_id, showCompleted=bool(show_completed))
            .execute()
        )
        items = [
            {
                "id": t.get("id"),
                "title": t.get("title", ""),
                "status": t.get("status"),
                "due": t.get("due"),
                "notes": t.get("notes"),
            }
            for t in resp.get("items", []) or []
        ]
        return {"status": "ok", "count": len(items), "tasks": items}

    def tasks_add(
        self,
        title: str,
        due: str | None = None,
        notes: str | None = None,
        tasklist_id: str = "@default",
    ) -> dict[str, Any]:
        svc = self._service()
        body: dict[str, Any] = {"title": title}
        if due:
            body["due"] = due
        if notes:
            body["notes"] = notes
        created = svc.tasks().insert(tasklist=tasklist_id, body=body).execute()
        return {
            "status": "created",
            "task_id": created.get("id"),
            "title": created.get("title"),
            "due": created.get("due"),
        }

    def tasks_complete(
        self, task_id: str, tasklist_id: str = "@default"
    ) -> dict[str, Any]:
        svc = self._service()
        updated = (
            svc.tasks()
            .patch(tasklist=tasklist_id, task=task_id, body={"status": "completed"})
            .execute()
        )
        return {
            "status": "completed",
            "task_id": updated.get("id", task_id),
            "title": updated.get("title", ""),
        }

    def get_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="tasks_list",
                description="List tasks from Google Tasks.",
                parameters={
                    "type": "object",
                    "properties": {
                        "tasklist_id": {"type": "string"},
                        "show_completed": {"type": "boolean"},
                    },
                },
                handler=self.tasks_list,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="tasks_add",
                description="Add a new task to Google Tasks.",
                parameters={
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "due": {"type": "string", "description": "Optional RFC3339 due date."},
                        "notes": {"type": "string"},
                        "tasklist_id": {"type": "string"},
                    },
                    "required": ["title"],
                },
                handler=self.tasks_add,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="tasks_complete",
                description="Mark a Google Task as completed by task_id.",
                parameters={
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string"},
                        "tasklist_id": {"type": "string"},
                    },
                    "required": ["task_id"],
                },
                handler=self.tasks_complete,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
        ]
