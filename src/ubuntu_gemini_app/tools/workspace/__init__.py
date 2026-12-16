"""Google Workspace plugin (Gmail, Calendar, Drive, Docs, Tasks)."""

from __future__ import annotations

from ubuntu_gemini_app.config import Settings
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin
from ubuntu_gemini_app.tools.workspace.auth import (
    TokenStore,
    WorkspaceAuthError,
    WorkspaceAuthManager,
)
from ubuntu_gemini_app.tools.workspace.calendar import CalendarTools
from ubuntu_gemini_app.tools.workspace.drive_docs import DriveDocsTools
from ubuntu_gemini_app.tools.workspace.gmail import GmailTools
from ubuntu_gemini_app.tools.workspace.tasks import TasksTools


class GoogleWorkspacePlugin(ToolPlugin):
    """Registers Gmail, Calendar, Drive, Docs, and Tasks tools."""

    name = "google_workspace"

    def __init__(
        self,
        settings: Settings,
        auth: WorkspaceAuthManager | None = None,
    ) -> None:
        self.auth = auth or WorkspaceAuthManager(settings)
        self.gmail = GmailTools(self.auth)
        self.calendar = CalendarTools(self.auth)
        self.drive_docs = DriveDocsTools(self.auth)
        self.tasks = TasksTools(self.auth)

    def get_tools(self) -> list[ToolDefinition]:
        return [
            *self.gmail.get_tools(),
            *self.calendar.get_tools(),
            *self.drive_docs.get_tools(),
            *self.tasks.get_tools(),
        ]


__all__ = [
    "CalendarTools",
    "DriveDocsTools",
    "GmailTools",
    "GoogleWorkspacePlugin",
    "TasksTools",
    "TokenStore",
    "WorkspaceAuthError",
    "WorkspaceAuthManager",
]
