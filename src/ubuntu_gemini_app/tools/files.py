"""Scoped local file search/read/write/organize tools and Wayland clipboard."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import shutil
from typing import Any

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin
from ubuntu_gemini_app.tools.system import CommandRunner, default_command_runner


class PathScopeError(PermissionError):
    """Raised when a requested path falls outside configured allowed directories."""


class ScopedFileManager:
    """Restricts all file operations strictly to explicitly allowed root directories."""

    def __init__(
        self,
        allowed_dirs: list[Path],
        clipboard_runner: CommandRunner | None = None,
    ) -> None:
        self.allowed_dirs = [p.expanduser().resolve() for p in allowed_dirs]
        self._run = clipboard_runner or default_command_runner

    def resolve_allowed(self, raw_path: str | Path) -> Path:
        """Resolve a path and guarantee it lives inside one of `allowed_dirs`."""
        candidate = Path(str(raw_path)).expanduser()
        if not candidate.is_absolute() and self.allowed_dirs:
            # Allow convenient shorthand like "Downloads/report.pdf" or "notes.txt"
            home_candidate = (Path.home() / candidate).resolve()
            if self._is_within_allowed(home_candidate):
                return home_candidate
            candidate = self.allowed_dirs[0] / candidate

        resolved = candidate.resolve()
        if not self._is_within_allowed(resolved):
            allowed_str = ", ".join(str(d) for d in self.allowed_dirs)
            raise PathScopeError(
                f"Access denied: '{resolved}' is outside allowed directories ({allowed_str})."
            )
        return resolved

    def _is_within_allowed(self, resolved: Path) -> bool:
        for root in self.allowed_dirs:
            try:
                resolved.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    def search_files(
        self,
        query: str = "",
        folder: str | None = None,
        limit: int = 15,
    ) -> dict[str, Any]:
        roots: list[Path]
        if folder:
            # Match folder shorthand like "Downloads" or full path
            folder_lower = folder.strip().lower()
            matched_root = next(
                (d for d in self.allowed_dirs if d.name.lower() == folder_lower),
                None,
            )
            roots = [matched_root] if matched_root else [self.resolve_allowed(folder)]
        else:
            roots = [d for d in self.allowed_dirs if d.is_dir()]

        tokens = [t.lower() for t in query.split() if t.strip()]
        matches: list[tuple[float, Path]] = []

        for root in roots:
            if not root.is_dir():
                continue
            for item in root.rglob("*"):
                if not item.is_file():
                    continue
                # Skip hidden dotfiles/directories inside allowed dirs
                if any(part.startswith(".") for part in item.relative_to(root).parts):
                    continue
                rel_lower = str(item.relative_to(root)).lower()
                if all(tok in rel_lower for tok in tokens):
                    try:
                        mtime = item.stat().st_mtime
                    except OSError:
                        mtime = 0.0
                    matches.append((mtime, item))

        # Most recently modified first (handles "latest PDF in Downloads" naturally)
        matches.sort(key=lambda pair: -pair[0])
        cap = max(1, min(int(limit), 50))
        results = []
        for mtime, p in matches[:cap]:
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            results.append(
                {
                    "name": p.name,
                    "path": str(p),
                    "size_bytes": size,
                    "modified": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(),
                }
            )
        return {"status": "ok", "count": len(results), "files": results}

    def read_text_file(self, path: str, max_chars: int = 8000) -> dict[str, Any]:
        target = self.resolve_allowed(path)
        if not target.is_file():
            return {"status": "error", "error": f"File not found: {target}"}
        content = target.read_text(encoding="utf-8", errors="replace")
        truncated = len(content) > max_chars
        return {
            "status": "ok",
            "path": str(target),
            "content": content[:max_chars],
            "truncated": truncated,
            "total_chars": len(content),
        }

    def create_or_update_file(
        self, path: str, content: str, append: bool = False
    ) -> dict[str, Any]:
        target = self.resolve_allowed(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if append else "w"
        with target.open(mode, encoding="utf-8") as fh:
            fh.write(content)
        return {
            "status": "ok",
            "path": str(target),
            "action": "appended" if append else "written",
            "chars": len(content),
        }

    def move_or_rename_file(self, src: str, dst: str) -> dict[str, Any]:
        src_path = self.resolve_allowed(src)
        dst_path = self.resolve_allowed(dst)
        if not src_path.exists():
            return {"status": "error", "error": f"Source path not found: {src_path}"}
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src_path), str(dst_path))
        return {"status": "ok", "src": str(src_path), "dst": str(dst_path)}

    def delete_file(self, path: str) -> dict[str, Any]:
        target = self.resolve_allowed(path)
        if not target.exists():
            return {"status": "error", "error": f"File not found: {target}"}
        if target.is_dir():
            return {
                "status": "error",
                "error": "Refusing to delete a directory; delete_file only removes single files.",
            }
        target.unlink()
        return {"status": "deleted", "path": str(target)}

    def get_clipboard(self) -> dict[str, Any]:
        res = self._run(["wl-paste", "--no-newline"], None)
        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or "Clipboard is empty or unavailable"}
        return {"status": "ok", "text": res.stdout}

    def set_clipboard(self, text: str) -> dict[str, Any]:
        res = self._run(["wl-copy"], text)
        if res.returncode != 0:
            return {"status": "error", "error": res.stderr or "Failed to write clipboard"}
        return {"status": "ok", "chars": len(text)}


class LocalFilesPlugin(ToolPlugin):
    """Exposes scoped local file management and Wayland clipboard tools."""

    name = "local_files"

    def __init__(
        self,
        allowed_dirs: list[Path],
        manager: ScopedFileManager | None = None,
    ) -> None:
        self.manager = manager or ScopedFileManager(allowed_dirs=allowed_dirs)

    def get_tools(self) -> list[ToolDefinition]:
        m = self.manager
        return [
            ToolDefinition(
                name="search_files",
                description=(
                    "Search files inside allowed local folders (Documents, Downloads, Desktop), "
                    "sorted newest first. Great for 'find the latest PDF in Downloads'."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Filename keywords or extension (e.g. 'pdf', 'invoice').",
                        },
                        "folder": {
                            "type": "string",
                            "description": "Optional folder name like 'Downloads', 'Documents', or 'Desktop'.",
                        },
                        "limit": {"type": "integer", "description": "Max results (default 15)."},
                    },
                },
                handler=m.search_files,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="read_text_file",
                description="Read a UTF-8 text file inside the allowed local directories.",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Path to the file to read."},
                        "max_chars": {"type": "integer", "description": "Max characters to read."},
                    },
                    "required": ["path"],
                },
                handler=m.read_text_file,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="create_or_update_file",
                description="Create, overwrite, or append to a text file inside allowed local directories.",
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                        "append": {"type": "boolean"},
                    },
                    "required": ["path", "content"],
                },
                handler=m.create_or_update_file,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="move_or_rename_file",
                description="Move or rename a file between locations inside allowed local directories.",
                parameters={
                    "type": "object",
                    "properties": {
                        "src": {"type": "string"},
                        "dst": {"type": "string"},
                    },
                    "required": ["src", "dst"],
                },
                handler=m.move_or_rename_file,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="delete_file",
                description="Permanently delete a single local file inside allowed directories (requires confirmation).",
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
                handler=m.delete_file,
                risk_tier=RiskTier.CONFIRM_REQUIRED,
                summary_builder=lambda a: f"Delete local file '{a.get('path')}'",
            ),
            ToolDefinition(
                name="get_clipboard",
                description="Read the current text contents of the Wayland clipboard.",
                parameters={"type": "object", "properties": {}},
                handler=m.get_clipboard,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="set_clipboard",
                description="Copy text to the Wayland clipboard.",
                parameters={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
                handler=m.set_clipboard,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
        ]
