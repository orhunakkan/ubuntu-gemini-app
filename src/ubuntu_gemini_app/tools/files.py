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
        trash_runner: CommandRunner | None = None,
    ) -> None:
        self.allowed_dirs = [p.expanduser().resolve() for p in allowed_dirs]
        self._run = clipboard_runner or default_command_runner
        self._trash_run = trash_runner or default_command_runner
        self._recent_trash: list[dict[str, Any]] = []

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

    def _raw_trash_entries(self) -> tuple[list[tuple[str, Path, str]] | None, str | None]:
        """Run `gio trash --list` and return `(entries, error)` where each entry is `(uri, resolved_orig, raw_orig)`."""
        res = self._trash_run(["gio", "trash", "--list"], None)
        if res.returncode != 0:
            return None, res.stderr or "Failed to list Trash."
        entries: list[tuple[str, Path, str]] = []
        for raw_line in res.stdout.splitlines():
            line = raw_line.strip()
            if not line or "\t" not in line:
                continue
            uri, raw_orig = line.split("\t", 1)
            uri = uri.strip()
            raw_orig = raw_orig.strip()
            if not uri or not raw_orig:
                continue
            orig_path = Path(raw_orig).expanduser().resolve()
            entries.append((uri, orig_path, raw_orig))
        return entries, None

    def delete_file(self, path: str, permanent: bool = False) -> dict[str, Any]:
        target = self.resolve_allowed(path)
        if not target.exists():
            return {"status": "error", "error": f"File not found: {target}"}
        if target.is_dir():
            return {
                "status": "error",
                "error": "Refusing to delete a directory; delete_file only removes single files.",
            }
        if permanent:
            target.unlink()
            return {"status": "deleted", "permanent": True, "path": str(target)}

        res = self._trash_run(["gio", "trash", str(target)], None)
        if res.returncode != 0:
            return {
                "status": "error",
                "error": res.stderr or f"Failed to move '{target}' to Trash.",
            }

        trash_uri: str | None = None
        raw_entries, _err = self._raw_trash_entries()
        if raw_entries:
            for uri, orig_path, _raw_orig in reversed(raw_entries):
                if orig_path == target:
                    trash_uri = uri
                    break

        self._recent_trash.append(
            {
                "original_path": str(target),
                "trash_uri": trash_uri,
                "trashed_at": datetime.now(tz=timezone.utc).isoformat(),
            }
        )
        if len(self._recent_trash) > 50:
            self._recent_trash = self._recent_trash[-50:]

        return {
            "status": "trashed",
            "permanent": False,
            "path": str(target),
            "trash_uri": trash_uri,
            "restorable": True,
        }

    def list_trash(self, limit: int = 20) -> dict[str, Any]:
        raw_entries, err = self._raw_trash_entries()
        if raw_entries is None:
            return {"status": "error", "error": err or "Failed to list Trash."}

        cap = max(1, min(int(limit), 100))
        items: list[dict[str, Any]] = []
        for uri, orig_path, _raw_orig in raw_entries:
            if not self._is_within_allowed(orig_path):
                continue
            items.append(
                {
                    "trash_uri": uri,
                    "original_path": str(orig_path),
                    "name": orig_path.name,
                }
            )
            if len(items) >= cap:
                break
        return {"status": "ok", "count": len(items), "items": items}

    def restore_trashed_file(self, target: str | None = None) -> dict[str, Any]:
        cleaned = (target or "").strip() if target is not None else ""
        raw_entries, err = self._raw_trash_entries()

        matched_uri: str | None = None
        matched_orig: Path | None = None

        if not cleaned:
            # Undo the most recent trashed file (in-memory history first, then Trash list)
            while self._recent_trash:
                recent = self._recent_trash[-1]
                recent_orig = Path(str(recent["original_path"])).expanduser().resolve()
                recent_uri = recent.get("trash_uri")
                if not recent_uri and raw_entries:
                    for uri, orig_path, _raw in reversed(raw_entries):
                        if orig_path == recent_orig:
                            recent_uri = uri
                            break
                if recent_uri:
                    matched_uri = str(recent_uri)
                    matched_orig = recent_orig
                    break
                self._recent_trash.pop()

            if matched_uri is None and raw_entries:
                for uri, orig_path, _raw in reversed(raw_entries):
                    if self._is_within_allowed(orig_path):
                        matched_uri = uri
                        matched_orig = orig_path
                        break

            if matched_uri is None or matched_orig is None:
                if raw_entries is None and err:
                    return {"status": "error", "error": err}
                return {
                    "status": "not_found",
                    "error": "No recently trashed files found inside allowed directories.",
                }
        else:
            if raw_entries is None:
                return {"status": "error", "error": err or "Failed to list Trash."}

            needle_lower = cleaned.lower()
            resolved_target: Path | None = None
            if not cleaned.startswith("trash:///"):
                try:
                    resolved_target = Path(cleaned).expanduser().resolve()
                except OSError:
                    resolved_target = None

            # Search priority: exact URI -> exact path -> exact filename -> substring
            for uri, orig_path, raw_orig in reversed(raw_entries):
                if uri == cleaned:
                    matched_uri, matched_orig = uri, orig_path
                    break
            if matched_uri is None:
                for uri, orig_path, raw_orig in reversed(raw_entries):
                    if raw_orig == cleaned or (resolved_target is not None and orig_path == resolved_target):
                        matched_uri, matched_orig = uri, orig_path
                        break
            if matched_uri is None:
                for uri, orig_path, _raw_orig in reversed(raw_entries):
                    if orig_path.name.lower() == needle_lower:
                        matched_uri, matched_orig = uri, orig_path
                        break
            if matched_uri is None:
                for uri, orig_path, _raw_orig in reversed(raw_entries):
                    if needle_lower in orig_path.name.lower() or needle_lower in str(orig_path).lower():
                        matched_uri, matched_orig = uri, orig_path
                        break

            if matched_uri is None or matched_orig is None:
                if (
                    resolved_target is not None
                    and (cleaned.startswith("/") or cleaned.startswith("~"))
                    and not self._is_within_allowed(resolved_target)
                ):
                    return {
                        "status": "error",
                        "error": (
                            f"Access denied: '{resolved_target}' is outside allowed directories."
                        ),
                    }
                return {
                    "status": "not_found",
                    "error": f"No trashed file matching '{cleaned}' found.",
                }

        if not self._is_within_allowed(matched_orig):
            allowed_str = ", ".join(str(d) for d in self.allowed_dirs)
            return {
                "status": "error",
                "error": (
                    f"Access denied: restore destination '{matched_orig}' is outside "
                    f"allowed directories ({allowed_str})."
                ),
            }

        res = self._trash_run(["gio", "trash", "--restore", matched_uri], None)
        if res.returncode != 0:
            return {
                "status": "error",
                "error": res.stderr or f"Failed to restore '{matched_uri}'.",
            }

        self._recent_trash = [
            entry
            for entry in self._recent_trash
            if entry.get("trash_uri") != matched_uri
            and str(entry.get("original_path")) != str(matched_orig)
        ]

        return {
            "status": "restored",
            "trash_uri": matched_uri,
            "original_path": str(matched_orig),
        }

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
                description=(
                    "Move a single local file inside allowed directories to XDG Trash (restorable) "
                    "by default, or permanently delete it when permanent=true (always requires confirmation)."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Path to the file to delete."},
                        "permanent": {
                            "type": "boolean",
                            "description": "If true, permanently unlink the file instead of moving it to Trash (default false).",
                        },
                    },
                    "required": ["path"],
                },
                handler=m.delete_file,
                risk_tier=RiskTier.CONFIRM_REQUIRED,
                summary_builder=lambda a: (
                    f"PERMANENTLY delete local file '{a.get('path')}' (cannot be undone)"
                    if a.get("permanent")
                    else f"Move local file '{a.get('path')}' to Trash"
                ),
            ),
            ToolDefinition(
                name="list_trash",
                description=(
                    "List recently trashed files originating from allowed local directories "
                    "that can be restored."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 100,
                            "description": "Maximum number of trash items to return (default 20).",
                        }
                    },
                },
                handler=m.list_trash,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="restore_trashed_file",
                description=(
                    "Restore a trashed file back to its original path inside allowed directories. "
                    "Omit target to undo the most recently trashed file."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "description": "Optional trash:/// URI, original path, or filename substring. Omit to restore the latest trashed file.",
                        }
                    },
                },
                handler=m.restore_trashed_file,
                risk_tier=RiskTier.SAFE_MUTATE,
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
