"""Starter Native Adapter 1: Scoped Terminal / Shell runner with strict READ vs CONFIRM gating."""

from __future__ import annotations

import logging
from pathlib import Path
import shlex
import subprocess
from typing import Any

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin
from ubuntu_gemini_app.tools.system import CommandResult, CommandRunner

logger = logging.getLogger(__name__)

# Shell metacharacters that can chain, redirect, or substitute commands -> always CONFIRM_REQUIRED
_SHELL_META_TOKENS = ("|", "&&", "||", ";", ">", "<", "`", "$(", "\n")

# Safe single-command allowlist for immediate READ execution (no mutating flags)
_READ_ONLY_SINGLE_CMDS = {
    "ls",
    "pwd",
    "whoami",
    "id",
    "hostname",
    "uname",
    "uptime",
    "date",
    "cal",
    "df",
    "du",
    "free",
    "ps",
    "pgrep",
    "which",
    "whereis",
    "cat",
    "head",
    "tail",
    "wc",
    "file",
    "stat",
    "echo",
    "env",
    "printenv",
    "lsb_release",
    "ip",
    "ss",
    "nmcli",
    "pactl",
    "wpctl",
    "lscpu",
    "lsblk",
    "lsusb",
    "lspci",
}

_READ_ONLY_SUBCOMMANDS: dict[str, set[str]] = {
    "git": {"status", "log", "diff", "branch", "show", "rev-parse", "tag", "remote"},
    "systemctl": {"status", "is-active", "is-enabled", "list-units", "list-timers"},
    "journalctl": {"-n", "--no-pager", "-u", "--user"},
    "docker": {"ps", "images", "logs", "stats", "info"},
    "uv": {"--version", "pip", "tree"},
    "web-to-app": {"list", "version", "--help"},
}


def classify_shell_command(command: str) -> RiskTier:
    """Classify a shell command as READ (strictly safe read-only) or CONFIRM_REQUIRED."""
    cmd = (command or "").strip()
    if not cmd:
        return RiskTier.CONFIRM_REQUIRED

    for meta in _SHELL_META_TOKENS:
        if meta in cmd:
            return RiskTier.CONFIRM_REQUIRED

    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return RiskTier.CONFIRM_REQUIRED
    if not tokens:
        return RiskTier.CONFIRM_REQUIRED

    prog = Path(tokens[0]).name

    # Extra guard for nmcli/wpctl/pactl/git so mutating subcommands require confirmation
    if prog == "nmcli":
        if len(tokens) >= 2 and tokens[1] in ("device", "connection", "general", "radio"):
            # Only status/show/read forms
            if any(flag in tokens[2:] for flag in ("on", "off", "up", "down", "delete", "modify", "add", "connect", "disconnect")):
                return RiskTier.CONFIRM_REQUIRED
            return RiskTier.READ
        return RiskTier.CONFIRM_REQUIRED

    if prog == "wpctl":
        return RiskTier.READ if (len(tokens) >= 2 and tokens[1] in ("status", "get-volume", "inspect")) else RiskTier.CONFIRM_REQUIRED

    if prog == "pactl":
        return RiskTier.READ if (len(tokens) >= 2 and tokens[1] in ("info", "list", "get-default-sink", "get-default-source")) else RiskTier.CONFIRM_REQUIRED

    if prog in _READ_ONLY_SINGLE_CMDS:
        return RiskTier.READ

    if prog in _READ_ONLY_SUBCOMMANDS:
        allowed_subs = _READ_ONLY_SUBCOMMANDS[prog]
        non_flag_args = [t for t in tokens[1:] if not t.startswith("-")]
        if non_flag_args and non_flag_args[0] in allowed_subs:
            # Guard `git branch -d/-D/-m` or `git remote add/remove`
            if prog == "git" and non_flag_args[0] == "branch" and any(
                f in tokens[2:] for f in ("-d", "-D", "-m", "-M", "--delete", "--move")
            ):
                return RiskTier.CONFIRM_REQUIRED
            if prog == "git" and non_flag_args[0] == "remote" and any(
                a in tokens[2:] for a in ("add", "remove", "rm", "set-url", "rename")
            ):
                return RiskTier.CONFIRM_REQUIRED
            return RiskTier.READ
        if prog == "journalctl" and any(t in allowed_subs for t in tokens[1:]):
            if "--vacuum-time" in cmd or "--vacuum-size" in cmd or "--rotate" in cmd:
                return RiskTier.CONFIRM_REQUIRED
            return RiskTier.READ

    return RiskTier.CONFIRM_REQUIRED


class TerminalRunnerPlugin(ToolPlugin):
    """Runs read-only diagnostic commands immediately and gates all mutating shell commands."""

    name = "native_terminal"

    def __init__(self, runner: CommandRunner | None = None) -> None:
        self._runner = runner

    def run_shell_command(
        self,
        command: str,
        cwd: str | None = None,
        timeout_seconds: int = 15,
    ) -> dict[str, Any]:
        work_dir = str(Path(cwd).expanduser()) if cwd else str(Path.home())
        timeout = max(1, min(int(timeout_seconds), 60))

        if self._runner is not None:
            res = self._runner(["bash", "-lc", command], None)
        else:
            try:
                proc = subprocess.run(
                    ["bash", "-lc", command],
                    cwd=work_dir,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
                res = CommandResult(proc.returncode, proc.stdout, proc.stderr)
            except subprocess.TimeoutExpired:
                return {"status": "timeout", "command": command, "timeout_seconds": timeout}

        max_out = 4000
        return {
            "status": "ok" if res.returncode == 0 else "error",
            "command": command,
            "cwd": work_dir,
            "returncode": res.returncode,
            "stdout": res.stdout[:max_out],
            "stderr": res.stderr[:max_out],
            "truncated": len(res.stdout) > max_out or len(res.stderr) > max_out,
        }

    def get_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="run_shell_command",
                description=(
                    "Run a Linux terminal command. Safe read-only inspection commands (ls, df, "
                    "free, ps, git status, systemctl status) run immediately; ANY mutating, "
                    "piped, or non-allowlisted command requires explicit spoken confirmation."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "cwd": {"type": "string", "description": "Optional working directory."},
                        "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 60},
                    },
                    "required": ["command"],
                },
                handler=self.run_shell_command,
                risk_tier=lambda a: classify_shell_command(str(a.get("command", ""))),
                summary_builder=lambda a: f"Run shell command: `{a.get('command', '')}`",
            )
        ]
