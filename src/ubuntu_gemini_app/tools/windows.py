"""Multi-backend GNOME Wayland / X11 window and workspace management tools."""

from __future__ import annotations

import ast
from difflib import SequenceMatcher
import json
import os
import re
import shutil
from typing import Any, Literal

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin
from ubuntu_gemini_app.tools.system import CommandResult, CommandRunner, default_command_runner

_WINDOW_CALLS_DEST = "org.gnome.Shell"
_WINDOW_CALLS_PATH = "/org/gnome/Shell/Extensions/Windows"
_WINDOW_CALLS_IFACE = "org.gnome.Shell.Extensions.Windows"

_UNSUPPORTED_WAYLAND_MSG = (
    "Window listing and control on GNOME Wayland requires the 'Window Calls' GNOME Shell "
    "extension. Run 'ubuntu-gemini-app setup-window-control' for setup instructions."
)


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _parse_gdbus_json_payload(stdout: str) -> Any | None:
    """Parse JSON wrapped in a `gdbus call` GVariant tuple like `('[...]',)`."""
    text = (stdout or "").strip()
    if not text:
        return None

    # Direct JSON (convenient for simplified outputs)
    if text.startswith("[") or text.startswith("{"):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

    # GVariant 1-tuple: ('[...]',) or ("...",)
    if text.startswith("(") and text.endswith(")"):
        inner = text[1:-1].strip()
        if inner.endswith(","):
            inner = inner[:-1].strip()
        try:
            unwrapped = ast.literal_eval(inner)
            if isinstance(unwrapped, str):
                return json.loads(unwrapped)
        except (SyntaxError, ValueError, json.JSONDecodeError):
            pass

    # Last-resort JSON array extraction
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return None
    return None


def _score_window(query: str, window: dict[str, Any]) -> float:
    q_norm = _normalize(query)
    if not q_norm:
        return 0.0

    title_norm = _normalize(str(window.get("title") or ""))
    class_norm = _normalize(str(window.get("wm_class") or ""))
    win_id_str = str(window.get("id") or "").strip().lower()

    if win_id_str and query.strip().lower() == win_id_str:
        return 1.0
    if q_norm in (title_norm, class_norm):
        return 1.0

    for field in (title_norm, class_norm):
        if field and (q_norm in field or field in q_norm):
            return 0.92

    combined = f"{title_norm} {class_norm}".strip()
    combined_tokens = set(combined.split())
    q_tokens = q_norm.split()

    best = 0.0
    for field in (title_norm, class_norm):
        if field:
            best = max(best, SequenceMatcher(None, q_norm, field).ratio())

    if q_tokens and combined_tokens:
        hits = 0.0
        for tok in q_tokens:
            if tok in combined_tokens or any(
                len(tok) >= 3 and (ct.startswith(tok) or tok.startswith(ct))
                for ct in combined_tokens
            ):
                hits += 1.0
            else:
                tok_ratio = max(SequenceMatcher(None, tok, ct).ratio() for ct in combined_tokens)
                if tok_ratio >= 0.78:
                    hits += tok_ratio
        best = max(best, (hits / len(q_tokens)) * 0.9)

    return best


class WindowManagerController:
    """Multi-backend window & workspace controller (GNOME Window Calls D-Bus, wmctrl X11, fallback)."""

    def __init__(
        self,
        runner: CommandRunner | None = None,
        session_type: str | None = None,
    ) -> None:
        self._run = runner or default_command_runner
        raw_session = session_type if session_type is not None else os.environ.get("XDG_SESSION_TYPE", "")
        self._session_type = raw_session.strip().lower()

    def _call_window_calls(self, method: str, *args: str) -> CommandResult:
        cmd = [
            "gdbus",
            "call",
            "--session",
            "--dest",
            _WINDOW_CALLS_DEST,
            "--object-path",
            _WINDOW_CALLS_PATH,
            "--method",
            f"{_WINDOW_CALLS_IFACE}.{method}",
            *args,
        ]
        return self._run(cmd, None)

    def _probe_window_calls_list(self) -> list[dict[str, Any]] | None:
        res = self._call_window_calls("List")
        if res.returncode != 0 or not res.stdout.strip():
            return None
        parsed = _parse_gdbus_json_payload(res.stdout)
        if not isinstance(parsed, list):
            return None
        windows: list[dict[str, Any]] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            windows.append(
                {
                    "id": item.get("id"),
                    "title": str(item.get("title") or ""),
                    "wm_class": str(item.get("wm_class") or ""),
                    "workspace": item.get("workspace", 0),
                    "focus": bool(item.get("focus", False)),
                    "in_current_workspace": bool(item.get("in_current_workspace", False)),
                }
            )
        return windows

    def _detect_backend(self) -> Literal["gnome_window_calls", "wmctrl", "none"]:
        if self._probe_window_calls_list() is not None:
            return "gnome_window_calls"
        if self._session_type == "x11" and shutil.which("wmctrl"):
            return "wmctrl"
        return "none"

    def _get_wmctrl_workspaces(self) -> tuple[int, int]:
        """Return `(current_index, total_workspaces)` via `wmctrl -d`."""
        res = self._run(["wmctrl", "-d"], None)
        if res.returncode != 0 or not res.stdout.strip():
            return 0, 1
        current = 0
        total = 0
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            try:
                idx = int(parts[0])
            except ValueError:
                continue
            total += 1
            if parts[1] == "*":
                current = idx
        return current, max(1, total)

    def _list_wmctrl_windows(self) -> list[dict[str, Any]] | None:
        res = self._run(["wmctrl", "-lpx"], None)
        if res.returncode != 0:
            return None
        current_ws, _ = self._get_wmctrl_workspaces()
        windows: list[dict[str, Any]] = []
        for raw_line in res.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            # Format: <win_id> <desktop> <pid> <wm_class> <client_host> <title...>
            parts = line.split(None, 5)
            if len(parts) < 5:
                continue
            win_id = parts[0]
            try:
                ws_idx = int(parts[1])
            except ValueError:
                continue
            if ws_idx < 0:
                continue
            wm_class = parts[3]
            title = parts[5].strip() if len(parts) >= 6 else ""
            windows.append(
                {
                    "id": win_id,
                    "title": title,
                    "wm_class": wm_class,
                    "workspace": ws_idx,
                    "focus": False,
                    "in_current_workspace": ws_idx == current_ws,
                }
            )
        return windows

    def get_workspace_info(self) -> dict[str, Any]:
        """Inspect GNOME workspace configuration (works even without Window Calls extension)."""
        num_res = self._run(
            ["gsettings", "get", "org.gnome.desktop.wm.preferences", "num-workspaces"], None
        )
        num_workspaces: int | None = None
        if num_res.returncode == 0:
            m = re.search(r"(\d+)", num_res.stdout)
            if m:
                num_workspaces = int(m.group(1))

        dyn_res = self._run(
            ["gsettings", "get", "org.gnome.mutter", "dynamic-workspaces"], None
        )
        if dyn_res.returncode != 0:
            dyn_res = self._run(
                ["gsettings", "get", "org.gnome.desktop.wm.preferences", "dynamic-workspaces"],
                None,
            )
        dynamic_workspaces: bool | None = None
        if dyn_res.returncode == 0:
            val = dyn_res.stdout.strip().lower()
            if val in ("true", "false"):
                dynamic_workspaces = val == "true"

        backend = self._detect_backend()
        return {
            "status": "ok",
            "session_type": self._session_type or "unknown",
            "backend": backend,
            "num_workspaces": num_workspaces,
            "dynamic_workspaces": dynamic_workspaces,
        }

    def list_windows(self) -> dict[str, Any]:
        gnome_windows = self._probe_window_calls_list()
        if gnome_windows is not None:
            return {
                "status": "ok",
                "backend": "gnome_window_calls",
                "count": len(gnome_windows),
                "windows": gnome_windows,
            }

        if self._session_type == "x11" and shutil.which("wmctrl"):
            wm_windows = self._list_wmctrl_windows()
            if wm_windows is None:
                return {"status": "error", "error": "Failed to list windows via wmctrl."}
            return {
                "status": "ok",
                "backend": "wmctrl",
                "count": len(wm_windows),
                "windows": wm_windows,
            }

        return {
            "status": "unsupported",
            "backend": "none",
            "error": _UNSUPPORTED_WAYLAND_MSG,
        }

    def _find_window(self, query: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        cleaned = (query or "").strip()
        if not cleaned:
            return None, {"status": "error", "error": "Window query cannot be empty."}
        listed = self.list_windows()
        if listed.get("status") != "ok":
            return None, listed
        windows = listed["windows"]
        if not windows:
            return None, {"status": "not_found", "query": cleaned, "windows": []}
        scored = sorted(
            ((_score_window(cleaned, w), w) for w in windows),
            key=lambda pair: -pair[0],
        )
        best_score, matched = scored[0]
        if best_score < 0.45:
            return None, {"status": "not_found", "query": cleaned, "windows": windows}
        return matched, listed

    def focus_window(self, query: str) -> dict[str, Any]:
        matched, listed = self._find_window(query)
        if matched is None:
            return listed
        backend = listed["backend"]
        win_id = str(matched["id"])

        if backend == "gnome_window_calls":
            res = self._call_window_calls("Activate", win_id)
        else:
            res = self._run(["wmctrl", "-ia", win_id], None)

        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or f"Failed to focus window '{query}'"}
        return {"status": "ok", "backend": backend, "window": matched}

    def minimize_window(self, query: str) -> dict[str, Any]:
        matched, listed = self._find_window(query)
        if matched is None:
            return listed
        backend = listed["backend"]
        win_id = str(matched["id"])

        if backend == "gnome_window_calls":
            res = self._call_window_calls("Minimize", win_id)
        else:
            res = self._run(["wmctrl", "-ir", win_id, "-b", "add,hidden"], None)

        if res.returncode != 0:
            return {
                "status": "error",
                "error": res.stderr or f"Failed to minimize window '{query}'",
            }
        return {"status": "ok", "backend": backend, "window": matched}

    def switch_workspace(self, workspace: int | str) -> dict[str, Any]:
        raw = str(workspace).strip().lower()
        if raw == "prev":
            raw = "previous"

        gnome_windows = self._probe_window_calls_list()
        if gnome_windows is not None:
            backend = "gnome_window_calls"
        elif self._session_type == "x11" and shutil.which("wmctrl"):
            backend = "wmctrl"
        else:
            return {
                "status": "unsupported",
                "backend": "none",
                "error": _UNSUPPORTED_WAYLAND_MSG,
            }

        target_idx: int
        if raw in ("next", "previous"):
            delta = 1 if raw == "next" else -1
            if backend == "wmctrl":
                current_idx, total = self._get_wmctrl_workspaces()
                target_idx = max(0, min(total - 1, current_idx + delta))
            else:
                current_idx = 0
                assert gnome_windows is not None
                for w in gnome_windows:
                    if w.get("focus") or w.get("in_current_workspace"):
                        try:
                            current_idx = int(w.get("workspace", 0))
                        except (TypeError, ValueError):
                            current_idx = 0
                        break
                target_idx = max(0, current_idx + delta)
        else:
            try:
                ws_num = int(raw)
            except ValueError:
                return {
                    "status": "error",
                    "error": f"Invalid workspace '{workspace}'. Use a 1-based number, 'next', or 'previous'.",
                }
            if ws_num < 1:
                return {"status": "error", "error": "Workspace number must be >= 1."}
            target_idx = ws_num - 1

        if backend == "wmctrl":
            res = self._run(["wmctrl", "-s", str(target_idx)], None)
            if res.returncode != 0:
                return {
                    "status": "error",
                    "error": res.stderr or f"Failed to switch to workspace {target_idx + 1}",
                }
            return {
                "status": "ok",
                "backend": "wmctrl",
                "workspace": target_idx + 1,
                "workspace_index": target_idx,
            }

        # GNOME Window Calls backend
        res = self._call_window_calls("ActivateWorkspace", str(target_idx))
        if res.returncode == 0:
            return {
                "status": "ok",
                "backend": "gnome_window_calls",
                "workspace": target_idx + 1,
                "workspace_index": target_idx,
            }

        # Fallback if extension version only supports window activation: focus a window on target_idx
        assert gnome_windows is not None
        for w in gnome_windows:
            if w.get("workspace") == target_idx:
                act = self._call_window_calls("Activate", str(w["id"]))
                if act.returncode == 0:
                    return {
                        "status": "ok",
                        "backend": "gnome_window_calls",
                        "workspace": target_idx + 1,
                        "workspace_index": target_idx,
                        "activated_window": w,
                    }

        return {
            "status": "unsupported",
            "backend": "gnome_window_calls",
            "error": (
                res.stderr
                or f"Could not switch directly to empty workspace {target_idx + 1} via Window Calls."
            ),
        }

    def move_window_to_workspace(self, query: str, workspace: int) -> dict[str, Any]:
        try:
            ws_num = int(workspace)
        except (TypeError, ValueError):
            return {"status": "error", "error": f"Invalid workspace number: {workspace}"}
        if ws_num < 1:
            return {"status": "error", "error": "Workspace number must be >= 1."}
        target_idx = ws_num - 1

        matched, listed = self._find_window(query)
        if matched is None:
            return listed
        backend = listed["backend"]
        win_id = str(matched["id"])

        if backend == "gnome_window_calls":
            res = self._call_window_calls("MoveToWorkspace", win_id, str(target_idx))
        else:
            res = self._run(["wmctrl", "-ir", win_id, "-t", str(target_idx)], None)

        if res.returncode != 0:
            return {
                "status": "error",
                "error": res.stderr or f"Failed to move window '{query}' to workspace {ws_num}",
            }
        return {
            "status": "ok",
            "backend": backend,
            "window": matched,
            "workspace": ws_num,
            "workspace_index": target_idx,
        }


class WindowControlPlugin(ToolPlugin):
    """Exposes GNOME Wayland / X11 window and workspace control tools."""

    name = "window_control"

    def __init__(self, controller: WindowManagerController | None = None) -> None:
        self.controller = controller or WindowManagerController()

    def get_tools(self) -> list[ToolDefinition]:
        c = self.controller
        return [
            ToolDefinition(
                name="get_workspace_info",
                description=(
                    "Inspect GNOME workspace settings (number of workspaces, dynamic-workspaces) "
                    "and check which window-control backend is active."
                ),
                parameters={"type": "object", "properties": {}},
                handler=c.get_workspace_info,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="list_windows",
                description="List open desktop windows with their titles, classes, and workspace indices.",
                parameters={"type": "object", "properties": {}},
                handler=c.list_windows,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="focus_window",
                description="Focus and raise an open desktop window by fuzzy-matching its title or app class.",
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Window title or application name (e.g. 'VS Code', 'Terminal').",
                        }
                    },
                    "required": ["query"],
                },
                handler=c.focus_window,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="minimize_window",
                description="Minimize an open desktop window by fuzzy-matching its title or app class.",
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Window title or application name to minimize.",
                        }
                    },
                    "required": ["query"],
                },
                handler=c.minimize_window,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="switch_workspace",
                description="Switch to a 1-based workspace number (e.g. '1', '2') or 'next' / 'previous'.",
                parameters={
                    "type": "object",
                    "properties": {
                        "workspace": {
                            "type": "string",
                            "description": "1-based workspace number (e.g. '1', '2') or 'next' / 'previous'.",
                        }
                    },
                    "required": ["workspace"],
                },
                handler=c.switch_workspace,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="move_window_to_workspace",
                description="Move an open desktop window to a target 1-based workspace number.",
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Window title or application name to move.",
                        },
                        "workspace": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "Target 1-based workspace number (e.g. 2).",
                        },
                    },
                    "required": ["query", "workspace"],
                },
                handler=c.move_window_to_workspace,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
        ]
