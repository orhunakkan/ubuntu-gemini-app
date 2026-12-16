"""Desktop entry indexer (native Linux + 66 WebToApp Google apps) and launcher."""

from __future__ import annotations

import configparser
from dataclasses import dataclass
from difflib import SequenceMatcher
import logging
from pathlib import Path
import re
import shlex
import shutil
import subprocess
from typing import Any, Callable

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin

logger = logging.getLogger(__name__)

_FIELD_CODE_RE = re.compile(r"%[fFuUdDnNickvm]")
_WEBTOAPP_ID_PREFIX = "io.github.orhunakkan.WebToApp."


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _strip_google_prefix(text: str) -> str:
    norm = _normalize(text)
    if norm.startswith("google "):
        return norm[len("google ") :]
    return norm


@dataclass(slots=True)
class DesktopApp:
    """Indexed .desktop application entry."""

    name: str
    desktop_id: str
    exec_cmd: str
    comment: str = ""
    wm_class: str = ""
    web_to_app_url: str = ""
    web_to_app_slug: str | None = None
    source_path: Path | None = None

    @property
    def is_web_app(self) -> bool:
        return bool(self.web_to_app_url or self.web_to_app_slug)

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "desktop_id": self.desktop_id,
            "is_web_app": self.is_web_app,
            "web_to_app_slug": self.web_to_app_slug,
            "url": self.web_to_app_url or None,
            "comment": self.comment or None,
        }


def parse_desktop_file(path: Path) -> DesktopApp | None:
    """Parse a single .desktop file, ignoring NoDisplay/Hidden entries."""
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read(path, encoding="utf-8")
    except Exception as exc:
        logger.debug("Skipping unreadable .desktop file %s: %s", path, exc)
        return None

    if "Desktop Entry" not in parser:
        return None

    entry = parser["Desktop Entry"]
    if entry.get("Type", "").strip() != "Application":
        return None
    if entry.get("NoDisplay", "false").strip().lower() == "true":
        return None
    if entry.get("Hidden", "false").strip().lower() == "true":
        return None

    name = entry.get("Name", "").strip()
    exec_cmd = entry.get("Exec", "").strip()
    if not name or not exec_cmd:
        return None

    comment = entry.get("Comment", "").strip()
    wm_class = entry.get("StartupWMClass", "").strip()
    web_url = entry.get("X-WebToApp-URL", "").strip()
    desktop_id = path.stem

    slug: str | None = None
    if desktop_id.startswith(_WEBTOAPP_ID_PREFIX):
        slug = desktop_id[len(_WEBTOAPP_ID_PREFIX) :]
    else:
        match = re.search(r"\bweb-to-app\s+run\s+([^\s]+)", exec_cmd)
        if match:
            slug = match.group(1).strip("\"'")

    return DesktopApp(
        name=name,
        desktop_id=desktop_id,
        exec_cmd=exec_cmd,
        comment=comment,
        wm_class=wm_class,
        web_to_app_url=web_url,
        web_to_app_slug=slug,
        source_path=path,
    )


def build_launch_argv(app: DesktopApp, *, web_to_app_bin: str | None = None) -> list[str]:
    """Build detached command argv for launching a DesktopApp."""
    if app.web_to_app_slug:
        wta = web_to_app_bin or shutil.which("web-to-app")
        if wta:
            return [wta, "run", app.web_to_app_slug]

    cleaned = _FIELD_CODE_RE.sub("", app.exec_cmd).strip()
    argv = shlex.split(cleaned)
    if not argv:
        raise ValueError(f"Empty Exec command for app '{app.name}'")
    return argv


class AppIndexer:
    """Scans native + WebToApp .desktop files and provides fuzzy search & launching."""

    def __init__(
        self,
        search_dirs: list[Path] | None = None,
        launcher: Callable[[list[str]], Any] | None = None,
    ) -> None:
        self.search_dirs = search_dirs or [
            Path.home() / ".local" / "share" / "applications",
            Path("/usr/share/applications"),
        ]
        self._launcher = launcher or self._default_launch
        self._apps: list[DesktopApp] = []
        self._indexed = False

    @staticmethod
    def _default_launch(argv: list[str]) -> int:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return proc.pid

    def refresh(self) -> list[DesktopApp]:
        """Re-scan all configured application directories."""
        seen_ids: set[str] = set()
        indexed: list[DesktopApp] = []
        for directory in self.search_dirs:
            if not directory.is_dir():
                continue
            for file_path in sorted(directory.glob("*.desktop")):
                app = parse_desktop_file(file_path)
                if app is None or app.desktop_id in seen_ids:
                    continue
                seen_ids.add(app.desktop_id)
                indexed.append(app)
        self._apps = indexed
        self._indexed = True
        return indexed

    @property
    def apps(self) -> list[DesktopApp]:
        if not self._indexed:
            self.refresh()
        return self._apps

    def _score(self, query: str, app: DesktopApp) -> float:
        q = _normalize(query)
        q_no_google = _strip_google_prefix(query)
        if not q:
            return 1.0

        name_n = _normalize(app.name)
        name_no_google = _strip_google_prefix(app.name)
        slug_n = _normalize((app.web_to_app_slug or "").replace("_", " "))
        comment_n = _normalize(app.comment)
        url_n = _normalize(app.web_to_app_url)
        wm_n = _normalize(app.wm_class)

        # Exact matches
        if q in (name_n, slug_n) or (q_no_google and q_no_google in (name_no_google, slug_n)):
            return 1.0

        # Prefix or whole-token match in name/slug
        candidates = [c for c in (name_n, name_no_google, slug_n) if c]
        best = 0.0
        for cand in candidates:
            if cand.startswith(q) or (q_no_google and cand.startswith(q_no_google)):
                best = max(best, 0.94)
            elif q in cand or (q_no_google and q_no_google in cand):
                best = max(best, 0.88)
            else:
                ratio = SequenceMatcher(None, q_no_google or q, cand).ratio()
                best = max(best, ratio * 0.85)

        # Domain / comment match (e.g., "colab.research.google.com" or "spreadsheet")
        if q in url_n or (q_no_google and q_no_google in url_n):
            best = max(best, 0.82)
        if q in comment_n or (q_no_google and q_no_google in comment_n):
            best = max(best, 0.72)
        if q in wm_n:
            best = max(best, 0.75)

        # Token overlap bonus
        q_tokens = set((q_no_google or q).split())
        name_tokens = set(name_n.split()) | set(slug_n.split())
        if q_tokens and name_tokens:
            overlap = len(q_tokens & name_tokens) / len(q_tokens)
            best = max(best, overlap * 0.9)

        return best

    def search(self, query: str = "", limit: int = 15) -> list[DesktopApp]:
        apps = self.apps
        if not query.strip():
            return apps[:limit]
        scored = [(self._score(query, app), app) for app in apps]
        scored = [pair for pair in scored if pair[0] >= 0.45]
        scored.sort(key=lambda pair: (-pair[0], pair[1].name.lower()))
        return [app for _, app in scored[:limit]]

    def find_best(self, name: str) -> DesktopApp | None:
        matches = self.search(name, limit=1)
        return matches[0] if matches else None

    def launch(self, name: str) -> dict[str, Any]:
        app = self.find_best(name)
        if app is None:
            # Refresh once in case a new app was installed
            self.refresh()
            app = self.find_best(name)
        if app is None:
            return {
                "status": "not_found",
                "error": f"No installed app matching '{name}'.",
            }
        argv = build_launch_argv(app)
        pid = self._launcher(argv)
        return {
            "status": "launched",
            "app": app.name,
            "desktop_id": app.desktop_id,
            "is_web_app": app.is_web_app,
            "command": argv,
            "pid": pid,
        }


class AppLauncherPlugin(ToolPlugin):
    """Exposes installed desktop & WebToApp listing and launching tools."""

    name = "app_launcher"

    def __init__(self, indexer: AppIndexer | None = None) -> None:
        self.indexer = indexer or AppIndexer()

    def get_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="list_installed_apps",
                description=(
                    "Search or list installed native Ubuntu applications and Google WebToApp apps "
                    "(e.g., Gmail, Colab, Docs, Drive, AI Studio, Keep, Meet, Cloud Console)."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Optional search query to filter apps (e.g. 'colab', 'mail', 'terminal').",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of apps to return (default 15).",
                        },
                    },
                },
                handler=self._list_installed_apps,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="open_app",
                description=(
                    "Launch an installed native Linux app or Google WebToApp application by name "
                    "(fuzzy matched, e.g. 'Google Colab', 'Gmail', 'Files', 'Settings')."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Application name to launch.",
                        }
                    },
                    "required": ["name"],
                },
                handler=self._open_app,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
        ]

    def _list_installed_apps(self, query: str = "", limit: int = 15) -> dict[str, Any]:
        matches = self.indexer.search(query=query, limit=max(1, min(limit, 50)))
        return {
            "status": "ok",
            "count": len(matches),
            "apps": [a.to_summary_dict() for a in matches],
        }

    def _open_app(self, name: str) -> dict[str, Any]:
        return self.indexer.launch(name)
