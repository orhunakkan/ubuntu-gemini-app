"""Starter Native Adapter 3: Local Ubuntu GNOME utilities & ~/ubuntu-apps suite."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
from typing import Any, Callable

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin
from ubuntu_gemini_app.tools.system import CommandRunner, default_command_runner

_GNOME_SETTINGS_PANELS = {
    "wifi": ["gnome-control-center", "wifi"],
    "network": ["gnome-control-center", "network"],
    "bluetooth": ["gnome-control-center", "bluetooth"],
    "sound": ["gnome-control-center", "sound"],
    "display": ["gnome-control-center", "display"],
    "power": ["gnome-control-center", "power"],
    "keyboard": ["gnome-control-center", "keyboard"],
    "appearance": ["gnome-control-center", "appearance"],
    "settings": ["gnome-control-center"],
    "files": ["nautilus"],
    "system_monitor": ["gnome-system-monitor"],
    "terminal": ["ptyxis"],
    "update_hub": ["gtk-launch", "io.github.orhunakkan.UpdateHub"],
}


class UbuntuAppsUtilityPlugin(ToolPlugin):
    """Controls native GNOME utilities and the user's ~/ubuntu-apps/ suite (UpdateHub, web-to-app, etc.)."""

    name = "native_ubuntu_apps"

    def __init__(
        self,
        *,
        ubuntu_apps_dir: Path | None = None,
        runner: CommandRunner | None = None,
        launcher: Callable[[list[str]], int] | None = None,
    ) -> None:
        self.ubuntu_apps_dir = ubuntu_apps_dir or (Path.home() / "ubuntu-apps")
        self._run = runner or default_command_runner
        self._launcher = launcher or self._default_launch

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

    def list_ubuntu_apps_suite(self) -> dict[str, Any]:
        projects: list[str] = []
        if self.ubuntu_apps_dir.is_dir():
            projects = sorted(
                p.name for p in self.ubuntu_apps_dir.iterdir() if p.is_dir() and not p.name.startswith(".")
            )

        web_to_app_bin = shutil.which("web-to-app")
        return {
            "status": "ok",
            "ubuntu_apps_dir": str(self.ubuntu_apps_dir),
            "projects": projects,
            "web_to_app_installed": bool(web_to_app_bin),
            "utilities": sorted(_GNOME_SETTINGS_PANELS.keys()),
        }

    def run_web_to_app(self, slug: str) -> dict[str, Any]:
        clean = slug.strip()
        if not clean:
            return {"status": "error", "error": "WebToApp slug cannot be empty."}
        wta = shutil.which("web-to-app") or "web-to-app"
        pid = self._launcher([wta, "run", clean])
        return {"status": "launched", "slug": clean, "pid": pid}

    def open_ubuntu_utility(
        self, utility: str, path: str | None = None
    ) -> dict[str, Any]:
        key = utility.strip().lower().replace("-", "_").replace(" ", "_")
        cmd = _GNOME_SETTINGS_PANELS.get(key)
        if cmd is None:
            return {
                "status": "error",
                "error": f"Unknown utility '{utility}'. Available: {', '.join(sorted(_GNOME_SETTINGS_PANELS))}",
            }
        argv = list(cmd)
        if key == "files" and path:
            argv.append(str(Path(path).expanduser()))
        if key == "terminal" and not shutil.which("ptyxis"):
            argv = ["gnome-terminal"]
        pid = self._launcher(argv)
        return {"status": "launched", "utility": key, "command": argv, "pid": pid}

    def send_desktop_notification(
        self, title: str, body: str = "", urgency: str = "normal"
    ) -> dict[str, Any]:
        level = urgency if urgency in ("low", "normal", "critical") else "normal"
        res = self._run(
            [
                "notify-send",
                "--app-name=Gemini Voice Agent",
                f"--urgency={level}",
                title,
                body,
            ],
            None,
        )
        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or "notify-send failed"}
        return {"status": "sent", "title": title, "urgency": level}

    def get_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="list_ubuntu_apps_suite",
                description="List the user's ~/ubuntu-apps/ projects and available GNOME utilities.",
                parameters={"type": "object", "properties": {}},
                handler=self.list_ubuntu_apps_suite,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="run_web_to_app",
                description="Directly launch a Google WebToApp desktop app by slug (e.g. 'colab', 'ai_studio', 'gmail', 'keep').",
                parameters={
                    "type": "object",
                    "properties": {"slug": {"type": "string"}},
                    "required": ["slug"],
                },
                handler=self.run_web_to_app,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="open_ubuntu_utility",
                description=(
                    "Open a native Ubuntu GNOME utility or settings panel: wifi, network, "
                    "bluetooth, sound, display, power, keyboard, appearance, settings, files, "
                    "system_monitor, terminal, update_hub."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "utility": {
                            "type": "string",
                            "enum": sorted(_GNOME_SETTINGS_PANELS.keys()),
                        },
                        "path": {
                            "type": "string",
                            "description": "Optional folder path when opening 'files'.",
                        },
                    },
                    "required": ["utility"],
                },
                handler=self.open_ubuntu_utility,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="send_desktop_notification",
                description="Show a desktop notification banner on Ubuntu GNOME.",
                parameters={
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "body": {"type": "string"},
                        "urgency": {"type": "string", "enum": ["low", "normal", "critical"]},
                    },
                    "required": ["title"],
                },
                handler=self.send_desktop_notification,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
        ]
