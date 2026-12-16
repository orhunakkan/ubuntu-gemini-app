"""Google Workspace OAuth2 authentication with GNOME Keyring + 0600 file fallback."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Callable

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from ubuntu_gemini_app.config import Settings

logger = logging.getLogger(__name__)

KEYRING_SERVICE = "ubuntu-gemini-app"
KEYRING_USERNAME = "google_workspace_oauth"

WORKSPACE_SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/tasks",
]


class WorkspaceAuthError(RuntimeError):
    """Raised when Google Workspace OAuth credentials or tokens are missing."""


class TokenStore:
    """Stores OAuth token JSON in GNOME Keyring (Secret Service) with 0600 file fallback."""

    def __init__(self, fallback_path: Path, *, use_keyring: bool = True) -> None:
        self.fallback_path = fallback_path
        self._use_keyring = use_keyring

    def load(self) -> str | None:
        if self._use_keyring:
            try:
                import keyring

                secret = keyring.get_password(KEYRING_SERVICE, KEYRING_USERNAME)
                if secret:
                    return secret
            except Exception as exc:
                logger.debug("Keyring unavailable on read, using file fallback: %s", exc)

        if self.fallback_path.is_file():
            return self.fallback_path.read_text(encoding="utf-8")
        return None

    def save(self, token_json: str) -> str:
        """Persist token JSON and return storage backend name ('keyring' or 'file')."""
        if self._use_keyring:
            try:
                import keyring

                keyring.set_password(KEYRING_SERVICE, KEYRING_USERNAME, token_json)
                return "keyring"
            except Exception as exc:
                logger.warning("Keyring unavailable on save (%s); falling back to 0600 file.", exc)

        self.fallback_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.fallback_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token_json)
        os.chmod(self.fallback_path, 0o600)
        return "file"

    def clear(self) -> None:
        if self._use_keyring:
            try:
                import keyring

                keyring.delete_password(KEYRING_SERVICE, KEYRING_USERNAME)
            except Exception:
                pass
        if self.fallback_path.exists():
            self.fallback_path.unlink()


class WorkspaceAuthManager:
    """Manages OAuth2 credentials and Google API client construction."""

    def __init__(
        self,
        settings: Settings,
        *,
        token_store: TokenStore | None = None,
        service_builder: Callable[[str, str, Any], Any] | None = None,
    ) -> None:
        self.settings = settings
        self.client_path = settings.google_oauth_client_path
        self.token_store = token_store or TokenStore(settings.google_oauth_token_path)
        self._service_builder = service_builder or self._default_service_builder
        self._services: dict[tuple[str, str], Any] = {}

    @staticmethod
    def _default_service_builder(api_name: str, version: str, creds: Credentials) -> Any:
        return build(api_name, version, credentials=creds, cache_discovery=False)

    def setup_instructions(self) -> str:
        return (
            f"Google Workspace OAuth client JSON not found at {self.client_path}.\n"
            "Setup steps:\n"
            "  1. In Google Cloud Console, enable Gmail, Calendar, Drive, Docs, and Tasks APIs.\n"
            "  2. Create an OAuth 2.0 Client ID of type 'Desktop app' and download the JSON.\n"
            f"  3. Save it to: {self.client_path}\n"
            "  4. Run: uv run ubuntu-gemini-app auth-google"
        )

    def get_credentials(self) -> Credentials:
        """Load cached credentials and silently refresh if expired."""
        raw = self.token_store.load()
        if not raw:
            if not self.client_path.is_file():
                raise WorkspaceAuthError(self.setup_instructions())
            raise WorkspaceAuthError(
                "Google Workspace is not signed in yet. Run: uv run ubuntu-gemini-app auth-google"
            )

        info = json.loads(raw)
        creds = Credentials.from_authorized_user_info(info, scopes=WORKSPACE_SCOPES)
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            self.token_store.save(creds.to_json())
        if not creds.valid:
            raise WorkspaceAuthError(
                "Stored Google Workspace token is invalid. Re-authenticate with: "
                "uv run ubuntu-gemini-app auth-google"
            )
        return creds

    def authenticate_interactive(self, port: int = 0) -> tuple[Credentials, str]:
        """Run the Desktop OAuth2 browser sign-in flow and store the refresh token."""
        if not self.client_path.is_file():
            raise WorkspaceAuthError(self.setup_instructions())
        flow = InstalledAppFlow.from_client_secrets_file(
            str(self.client_path), WORKSPACE_SCOPES
        )
        creds = flow.run_local_server(port=port)
        backend = self.token_store.save(creds.to_json())
        self._services.clear()
        return creds, backend

    def get_service(self, api_name: str, version: str) -> Any:
        key = (api_name, version)
        if key not in self._services:
            creds = self.get_credentials()
            self._services[key] = self._service_builder(api_name, version, creds)
        return self._services[key]

    def status(self) -> dict[str, Any]:
        return {
            "client_json_exists": self.client_path.is_file(),
            "client_json_path": str(self.client_path),
            "token_present": bool(self.token_store.load()),
        }
