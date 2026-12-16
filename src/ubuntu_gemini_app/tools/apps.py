"""Desktop entry indexer (native Linux + 66 WebToApp Google apps) and launcher."""

from __future__ import annotations

import configparser
from dataclasses import dataclass
from difflib import SequenceMatcher
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
from typing import Any, Callable

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin

logger = logging.getLogger(__name__)

_FIELD_CODE_RE = re.compile(r"%[fFuUdDnNickvm]")
_WEBTOAPP_ID_PREFIX = "io.github.orhunakkan.WebToApp."

# Background daemons / session components that close_all_apps must NEVER touch
_PROTECTED_PROCESS_NAMES = {
    "systemd",
    "gnome-shell",
    "mutter",
    "pipewire",
    "pipewire-pulse",
    "wireplumber",
    "dbus-daemon",
    "dbus-broker",
    "gnome-session-binary",
    "gnome-keyring-daemon",
    "ssh-agent",
    "xdg-desktop-portal",
    "xdg-desktop-portal-gnome",
    "xdg-desktop-portal-gtk",
    "update-notifier",
    "evolution-alarm-notify",
    "ubuntu-gemini-app",
    "parec",
    "pacat",
    "lumen-sync",
    "mpris-proxy",
}

_CHROME_HELPER_FLAGS = (
    "--type=renderer",
    "--type=gpu-process",
    "--type=utility",
    "--type=zygote",
    "--type=crashpad-handler",
    "--type=broker",
    "--type=ppapi",
)

_EXEC_WRAPPERS = {"env", "sh", "bash", "flatpak", "snap", "gtk-launch", "dbus-launch"}


@dataclass(slots=True)
class RunningProcess:
    """Snapshot of one user process from `ps`."""

    pid: int
    ppid: int
    comm: str
    args: str


def _default_list_processes() -> list[RunningProcess]:
    user = os.environ.get("USER") or str(os.getuid())
    res = subprocess.run(
        ["ps", "-u", user, "-o", "pid=,ppid=,comm=,args="],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if res.returncode != 0:
        return []
    procs: list[RunningProcess] = []
    for line in res.stdout.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        procs.append(RunningProcess(pid=pid, ppid=ppid, comm=parts[2], args=parts[3]))
    return procs


def _default_terminate_pid(pid: int) -> bool:
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return False


def _extract_primary_binary(app: DesktopApp) -> str:
    """Extract the primary executable basename from a .desktop Exec line."""
    cleaned = _FIELD_CODE_RE.sub("", app.exec_cmd).strip()
    try:
        tokens = shlex.split(cleaned)
    except ValueError:
        return ""
    for tok in tokens:
        if "=" in tok and not tok.startswith("/"):
            continue
        base = Path(tok).name.lower()
        if base in _EXEC_WRAPPERS:
            continue
        return base
    return ""


def _is_chromium_helper(proc: RunningProcess) -> bool:
    if "crashpad" in proc.comm.lower() or "crashpad_handler" in proc.args:
        return True
    return any(flag in proc.args for flag in _CHROME_HELPER_FLAGS)


def _is_protected_process(proc: RunningProcess) -> bool:
    comm_l = proc.comm.lower()
    args_l = proc.args.lower()
    if comm_l in _PROTECTED_PROCESS_NAMES:
        return True
    if any(
        marker in args_l
        for marker in (
            "ubuntu_gemini_app",
            "ubuntu-gemini-app",
            "gtk4_pill.py",
            "topbar_indicator.py",
            "/usr/libexec/",
            "gsd-",
            "gvfs",
            "at-spi",
            "ibus-",
            "evolution-",
            "kraken_lcd",
            "chrome-profile",
            "chrome-devtools-mcp",
        )
    ):
        return True
    return proc.pid == os.getpid()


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
        process_lister: Callable[[], list[RunningProcess]] | None = None,
        terminator: Callable[[int], bool] | None = None,
    ) -> None:
        self.search_dirs = search_dirs or [
            Path.home() / ".local" / "share" / "applications",
            Path("/usr/share/applications"),
        ]
        self._launcher = launcher or self._default_launch
        self._list_processes = process_lister or _default_list_processes
        self._terminate_pid = terminator or _default_terminate_pid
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

    def _match_process_to_app(self, app: DesktopApp, procs: list[RunningProcess]) -> list[int]:
        """Return root PIDs belonging to `app`, avoiding Chromium helper/system processes."""
        matched: list[int] = []
        if app.is_web_app:
            slug = app.web_to_app_slug or ""
            url = (app.web_to_app_url or "").rstrip("/")
            for proc in procs:
                if _is_protected_process(proc) or _is_chromium_helper(proc):
                    continue
                args = proc.args
                if slug and (
                    f"/web-to-app/apps/{slug}/chrome" in args
                    or f"web-to-app run {slug}" in args
                ):
                    matched.append(proc.pid)
                elif url and f"--app={url}" in args:
                    matched.append(proc.pid)
            return matched

        primary_bin = _extract_primary_binary(app)
        if not primary_bin or primary_bin in _PROTECTED_PROCESS_NAMES:
            return []

        # Map well-known browser wrapper names to their actual binary name
        bin_aliases = {primary_bin}
        if primary_bin in ("google-chrome-stable", "google-chrome"):
            bin_aliases.add("chrome")
        if primary_bin == "chromium-browser":
            bin_aliases.add("chromium")

        wm_lower = app.wm_class.lower().strip()
        for proc in procs:
            if _is_protected_process(proc) or _is_chromium_helper(proc):
                continue
            # Never match isolated WebToApp Chrome instances as main Google Chrome
            if "/web-to-app/apps/" in proc.args or "--app=" in proc.args:
                continue
            try:
                argv0_name = Path(shlex.split(proc.args)[0]).name.lower()
            except (ValueError, IndexError):
                argv0_name = ""
            comm_l = proc.comm.lower()
            if (
                argv0_name in bin_aliases
                or comm_l in bin_aliases
                or (wm_lower and len(wm_lower) >= 4 and comm_l == wm_lower)
            ):
                matched.append(proc.pid)
        return matched

    def list_running(self) -> list[dict[str, Any]]:
        """Identify currently running desktop/WebToApp applications."""
        procs = self._list_processes()
        running: list[dict[str, Any]] = []
        seen_pids: set[int] = set()
        for app in self.apps:
            pids = [p for p in self._match_process_to_app(app, procs) if p not in seen_pids]
            if pids:
                seen_pids.update(pids)
                running.append(
                    {
                        "name": app.name,
                        "desktop_id": app.desktop_id,
                        "is_web_app": app.is_web_app,
                        "pids": pids,
                    }
                )
        return running

    def close(self, name: str) -> dict[str, Any]:
        """Gracefully close a running desktop or WebToApp application via SIGTERM."""
        app = self.find_best(name)
        if app is None:
            return {"status": "not_found", "error": f"No installed app matching '{name}'."}

        procs = self._list_processes()
        pids = self._match_process_to_app(app, procs)
        if not pids:
            if app.is_web_app:
                return {
                    "status": "not_running",
                    "app": app.name,
                    "message": (
                        f"'{app.name}' is not running as an isolated process "
                        "(if it uses your shared main Google Chrome profile, close Google Chrome "
                        "or close its window directly)."
                    ),
                }
            return {
                "status": "not_running",
                "app": app.name,
                "message": f"'{app.name}' does not appear to be running.",
            }

        closed_pids = [pid for pid in pids if self._terminate_pid(pid)]
        return {
            "status": "closed" if closed_pids else "not_running",
            "app": app.name,
            "desktop_id": app.desktop_id,
            "closed_pids": closed_pids,
        }

    def close_all(self, exclude: list[str] | None = None) -> dict[str, Any]:
        """Gracefully close all open matched user desktop apps (excluding protected/excluded apps)."""
        excluded_terms = [_normalize(e) for e in (exclude or []) if e.strip()]
        running = self.list_running()
        closed_apps: list[str] = []
        skipped_apps: list[str] = []

        for entry in running:
            name_n = _normalize(entry["name"])
            if any(term and (term in name_n or name_n in term) for term in excluded_terms):
                skipped_apps.append(entry["name"])
                continue
            closed_any = False
            for pid in entry["pids"]:
                if self._terminate_pid(pid):
                    closed_any = True
            if closed_any:
                closed_apps.append(entry["name"])

        return {
            "status": "closed" if closed_apps else "noop",
            "closed_count": len(closed_apps),
            "closed_apps": closed_apps,
            "skipped_apps": skipped_apps,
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
            ToolDefinition(
                name="list_running_apps",
                description="List currently open desktop applications and isolated WebToApp windows.",
                parameters={"type": "object", "properties": {}},
                handler=self._list_running_apps,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="close_app",
                description=(
                    "Gracefully close a running desktop application or isolated WebToApp window by name. "
                    "Requires one-time confirmation so the user can check if their work is saved."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Application name to close (e.g. 'Visual Studio Code', 'Google Chrome', 'Files').",
                        }
                    },
                    "required": ["name"],
                },
                handler=self._close_app,
                risk_tier=RiskTier.CONFIRM_REQUIRED,
                summary_builder=lambda a: (
                    f"Close '{a.get('name')}' (confirm your work is saved)"
                ),
            ),
            ToolDefinition(
                name="close_all_apps",
                description=(
                    "Gracefully close all open desktop applications (never closes GNOME Shell, "
                    "system services, or this voice agent). Requires one-time confirmation so the "
                    "user can check if their work is saved."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "exclude": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional app names to keep open (e.g. ['Chrome']).",
                        }
                    },
                },
                handler=self._close_all_apps,
                risk_tier=RiskTier.CONFIRM_REQUIRED,
                summary_builder=lambda a: (
                    "Close all open desktop applications"
                    + (
                        f" except {', '.join(a['exclude'])}"
                        if a.get("exclude")
                        else ""
                    )
                    + " (confirm your work is saved)"
                ),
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

    def _list_running_apps(self) -> dict[str, Any]:
        running = self.indexer.list_running()
        return {"status": "ok", "count": len(running), "apps": running}

    def _close_app(self, name: str) -> dict[str, Any]:
        return self.indexer.close(name)

    def _close_all_apps(self, exclude: list[str] | None = None) -> dict[str, Any]:
        return self.indexer.close_all(exclude=exclude)
