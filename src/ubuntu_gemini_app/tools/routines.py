"""Declarative Voice Routines (Macros) with TOML persistence and SafetyGate risk aggregation."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time
from difflib import SequenceMatcher
import inspect
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import tomllib
from typing import Any

from ubuntu_gemini_app.safety.gate import RiskTier
from ubuntu_gemini_app.tools.registry import ToolDefinition, ToolPlugin, ToolRegistry

logger = logging.getLogger(__name__)

_SLUG_RE = re.compile(r"^[a-z0-9_-]+$")
_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")

_RISK_ORDER: dict[RiskTier, int] = {
    RiskTier.READ: 0,
    RiskTier.SAFE_MUTATE: 1,
    RiskTier.CONFIRM_REQUIRED: 2,
}


@dataclass(slots=True)
class RoutineStep:
    """One sequential tool invocation inside a voice routine."""

    tool: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class RoutineDefinition:
    """Declarative voice routine definition (built-in or user-defined in config.toml)."""

    slug: str
    name: str
    description: str
    triggers: list[str]
    steps: list[RoutineStep]
    speak_summary: str = ""
    builtin: bool = False

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "name": self.name,
            "description": self.description,
            "triggers": list(self.triggers),
            "steps": [{"tool": s.tool, "args": dict(s.args)} for s in self.steps],
            "speak_summary": self.speak_summary,
            "builtin": self.builtin,
        }


def _default_builtin_routines() -> dict[str, RoutineDefinition]:
    """Return fresh copies of the three built-in default routines."""
    return {
        "focus_mode": RoutineDefinition(
            slug="focus_mode",
            name="Focus Mode",
            description="Pause media, enable Do Not Disturb, and start a 45-minute focus timer.",
            triggers=["focus mode", "deep work", "start focusing", "time to focus"],
            steps=[
                RoutineStep(tool="media_control", args={"action": "pause"}),
                RoutineStep(tool="set_do_not_disturb", args={"enabled": True}),
                RoutineStep(tool="set_timer", args={"seconds": 2700, "label": "Focus Session"}),
            ],
            speak_summary=(
                "Focus mode is active: media paused, Do Not Disturb enabled, "
                "and a 45-minute focus timer started."
            ),
            builtin=True,
        ),
        "morning_briefing": RoutineDefinition(
            slug="morning_briefing",
            name="Morning Briefing",
            description="List today's calendar events, check unread emails, and list open tasks.",
            triggers=["morning briefing", "start my day", "daily briefing", "good morning"],
            steps=[
                RoutineStep(tool="calendar_list_events", args={"max_results": 10}),
                RoutineStep(tool="gmail_search", args={"query": "is:unread", "max_results": 5}),
                RoutineStep(tool="tasks_list", args={"show_completed": False}),
            ],
            speak_summary="Morning briefing collected across calendar, unread emails, and tasks.",
            builtin=True,
        ),
        "end_of_day": RoutineDefinition(
            slug="end_of_day",
            name="End of Day",
            description="List running apps, pending tasks, and active timers to wrap up the day.",
            triggers=["end of day", "wrap up", "wrapping up", "daily wrap up"],
            steps=[
                RoutineStep(tool="list_running_apps", args={}),
                RoutineStep(tool="tasks_list", args={"show_completed": False}),
                RoutineStep(tool="list_timers", args={}),
            ],
            speak_summary="End-of-day summary collected across running apps, tasks, and timers.",
            builtin=True,
        ),
    }


BUILTIN_ROUTINE_SLUGS: frozenset[str] = frozenset(_default_builtin_routines().keys())


# ---------------------------------------------------------------------------
# Stdlib-only TOML serializer (round-trips cleanly with tomllib)
# ---------------------------------------------------------------------------


def _format_toml_key(key: str) -> str:
    if _BARE_KEY_RE.match(key):
        return key
    return json.dumps(key, ensure_ascii=False)


def _format_toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (datetime, date, dt_time)):
        return value.isoformat()
    if isinstance(value, list):
        inner = ", ".join(_format_toml_value(item) for item in value)
        return f"[{inner}]"
    if isinstance(value, dict):
        pairs = [f"{_format_toml_key(str(k))} = {_format_toml_value(v)}" for k, v in value.items()]
        return "{ " + ", ".join(pairs) + " }" if pairs else "{}"
    return json.dumps(str(value), ensure_ascii=False)


def _is_array_of_tables(value: Any) -> bool:
    return isinstance(value, list) and len(value) > 0 and all(isinstance(x, dict) for x in value)


def _emit_table(
    lines: list[str],
    table: dict[str, Any],
    prefix: tuple[str, ...],
    *,
    inline_dict_keys: frozenset[str] = frozenset({"args", "env"}),
) -> None:
    scalars: list[tuple[str, Any]] = []
    subtables: list[tuple[str, dict[str, Any]]] = []
    array_tables: list[tuple[str, list[dict[str, Any]]]] = []

    for key, val in table.items():
        if val is None:
            continue
        k_str = str(key)
        if isinstance(val, dict):
            if k_str in inline_dict_keys or not val:
                scalars.append((k_str, val))
            else:
                subtables.append((k_str, val))
        elif _is_array_of_tables(val):
            array_tables.append((k_str, val))
        else:
            scalars.append((k_str, val))

    if prefix and (scalars or (not subtables and not array_tables)):
        if lines and lines[-1] != "":
            lines.append("")
        header = ".".join(_format_toml_key(p) for p in prefix)
        lines.append(f"[{header}]")

    for k_str, val in scalars:
        lines.append(f"{_format_toml_key(k_str)} = {_format_toml_value(val)}")

    for k_str, items in array_tables:
        header = ".".join(_format_toml_key(p) for p in (*prefix, k_str))
        for item in items:
            if lines and lines[-1] != "":
                lines.append("")
            lines.append(f"[[{header}]]")
            for ik, iv in item.items():
                if iv is None:
                    continue
                lines.append(f"{_format_toml_key(str(ik))} = {_format_toml_value(iv)}")

    for k_str, sub in subtables:
        _emit_table(lines, sub, (*prefix, k_str), inline_dict_keys=inline_dict_keys)


def dump_toml(data: dict[str, Any]) -> str:
    """Serialize a nested dict into valid TOML preserving all top-level tables."""
    lines: list[str] = []
    _emit_table(lines, data, ())
    if not lines:
        return ""
    return "\n".join(lines).rstrip() + "\n"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _is_workspace_auth_error(exc: Exception) -> bool:
    return type(exc).__name__ == "WorkspaceAuthError"


# ---------------------------------------------------------------------------
# RoutineManager & RoutinesPlugin
# ---------------------------------------------------------------------------


class RoutineManager:
    """Loads, matches, persists, risk-checks, and executes declarative voice routines."""

    def __init__(self, config_path: Path, registry: ToolRegistry) -> None:
        self.config_path = Path(config_path).expanduser()
        self.registry = registry

    def _read_config_toml(self) -> dict[str, Any]:
        if not self.config_path.is_file():
            return {}
        try:
            raw = tomllib.loads(self.config_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception as exc:
            logger.warning("Failed parsing routines config %s: %s", self.config_path, exc)
            return {}

    def load_routines(self) -> dict[str, RoutineDefinition]:
        """Merge built-in default routines with `[routines.<slug>]` from config.toml."""
        routines = _default_builtin_routines()
        raw = self._read_config_toml()
        user_tbl = raw.get("routines", {})
        if not isinstance(user_tbl, dict):
            return routines

        for raw_slug, entry in user_tbl.items():
            slug = str(raw_slug).strip().lower()
            if not slug or not isinstance(entry, dict):
                continue
            raw_steps = entry.get("steps", [])
            steps: list[RoutineStep] = []
            if isinstance(raw_steps, list):
                for item in raw_steps:
                    if not isinstance(item, dict):
                        continue
                    tool_name = str(item.get("tool") or "").strip()
                    if not tool_name:
                        continue
                    step_args = item.get("args")
                    steps.append(
                        RoutineStep(
                            tool=tool_name,
                            args=dict(step_args) if isinstance(step_args, dict) else {},
                        )
                    )

            raw_triggers = entry.get("triggers", [])
            triggers = (
                [str(t).strip() for t in raw_triggers if str(t).strip()]
                if isinstance(raw_triggers, list)
                else []
            )
            name = str(entry.get("name") or slug.replace("_", " ").title()).strip()
            description = str(entry.get("description") or "").strip()
            speak_summary = str(entry.get("speak_summary") or "").strip()

            routines[slug] = RoutineDefinition(
                slug=slug,
                name=name,
                description=description,
                triggers=triggers,
                steps=steps,
                speak_summary=speak_summary,
                builtin=False,
            )
        return routines

    def find_routine(self, query: str) -> RoutineDefinition | None:
        """Find a routine by exact slug, trigger substring, or fuzzy match (>= 0.55)."""
        q = (query or "").strip().lower()
        if not q:
            return None
        routines = self.load_routines()
        q_slug = re.sub(r"[\s-]+", "_", q)

        # 1. Exact slug match
        if q in routines:
            return routines[q]
        if q_slug in routines:
            return routines[q_slug]

        # 2. Exact name or trigger match
        for routine in routines.values():
            if routine.name.lower() == q:
                return routine
            for trigger in routine.triggers:
                if trigger.lower() == q:
                    return routine

        # 3. Trigger phrase substring match
        best_sub: tuple[int, RoutineDefinition] | None = None
        for routine in routines.values():
            for trigger in routine.triggers:
                t_low = trigger.lower()
                if t_low and (t_low in q or q in t_low):
                    score = len(t_low)
                    if best_sub is None or score > best_sub[0]:
                        best_sub = (score, routine)
            name_low = routine.name.lower()
            if name_low and (name_low in q or q in name_low):
                score = len(name_low)
                if best_sub is None or score > best_sub[0]:
                    best_sub = (score, routine)
        if best_sub is not None:
            return best_sub[1]

        # 4. Fuzzy match (SequenceMatcher >= 0.55) across slug, name, and triggers
        best_ratio = 0.0
        best_routine: RoutineDefinition | None = None
        for routine in routines.values():
            candidates = [
                routine.slug,
                routine.slug.replace("_", " "),
                routine.name.lower(),
                *(t.lower() for t in routine.triggers),
            ]
            for cand in candidates:
                if not cand:
                    continue
                ratio = SequenceMatcher(None, q, cand).ratio()
                if ratio > best_ratio:
                    best_ratio = ratio
                    best_routine = routine

        return best_routine if best_ratio >= 0.55 else None

    def resolve_routine_risk(self, args: dict[str, Any]) -> RiskTier:
        """Aggregate SafetyGate risk tier across every step of the target routine."""
        query = str(args.get("routine") or args.get("name_or_slug") or "").strip()
        routine = self.find_routine(query)
        if routine is None:
            return RiskTier.READ

        highest = RiskTier.READ
        for step in routine.steps:
            if step.tool == "run_routine":
                # Recursive steps are rejected immediately in run_routine without prompting
                return RiskTier.READ
            tool_def = self.registry.get(step.tool)
            if tool_def is None:
                continue
            step_risk = tool_def.resolve_risk(dict(step.args))
            if _RISK_ORDER[step_risk] > _RISK_ORDER[highest]:
                highest = step_risk
        return highest

    def describe_routine_action(self, args: dict[str, Any]) -> str:
        """Build a clear confirmation summary listing the routine name and high-impact steps."""
        query = str(args.get("routine") or args.get("name_or_slug") or "").strip()
        routine = self.find_routine(query)
        if routine is None:
            return f"Run routine '{query}'"

        high_impact: list[str] = []
        for step in routine.steps:
            tool_def = self.registry.get(step.tool)
            if tool_def is None:
                continue
            step_args = dict(step.args)
            if tool_def.resolve_risk(step_args) == RiskTier.CONFIRM_REQUIRED:
                high_impact.append(tool_def.describe_action(step_args))

        if high_impact:
            joined = "; ".join(high_impact)
            return f"Run routine '{routine.name}' ({routine.slug}) with high-impact steps: {joined}"
        return f"Run routine '{routine.name}' ({routine.slug}) ({len(routine.steps)} steps)"

    async def run_routine(self, name_or_slug: str) -> dict[str, Any]:
        """Execute a routine's steps sequentially via underlying handlers (no nested prompting)."""
        routine = self.find_routine(name_or_slug)
        if routine is None:
            return {
                "status": "error",
                "error": f"Routine '{name_or_slug}' not found.",
                "available": sorted(self.load_routines().keys()),
            }

        for step in routine.steps:
            if step.tool == "run_routine":
                return {
                    "status": "error",
                    "routine": routine.slug,
                    "name": routine.name,
                    "error": "Self-referential 'run_routine' steps are not allowed.",
                }

        step_reports: list[dict[str, Any]] = []
        for step in routine.steps:
            step_args = dict(step.args)
            tool_def = self.registry.get(step.tool)
            if tool_def is None:
                step_reports.append(
                    {
                        "tool": step.tool,
                        "args": step_args,
                        "status": "skipped",
                        "skipped_reason": f"Tool '{step.tool}' is not registered.",
                    }
                )
                continue

            try:
                raw_res = tool_def.handler(**step_args)
                if inspect.isawaitable(raw_res):
                    raw_res = await raw_res
                if isinstance(raw_res, dict):
                    step_status = str(raw_res.get("status", "ok"))
                    report: dict[str, Any] = {
                        "tool": step.tool,
                        "args": step_args,
                        "status": step_status,
                        "result": raw_res,
                    }
                    if step_status == "unsupported":
                        report["status"] = "skipped"
                        report["skipped_reason"] = str(
                            raw_res.get("error") or "Tool is unsupported in this environment."
                        )
                    step_reports.append(report)
                else:
                    step_reports.append(
                        {
                            "tool": step.tool,
                            "args": step_args,
                            "status": "ok",
                            "result": raw_res,
                        }
                    )
            except Exception as exc:
                if _is_workspace_auth_error(exc):
                    step_reports.append(
                        {
                            "tool": step.tool,
                            "args": step_args,
                            "status": "skipped",
                            "skipped_reason": str(exc),
                        }
                    )
                else:
                    logger.warning(
                        "Routine '%s' step '%s' failed: %s", routine.slug, step.tool, exc
                    )
                    step_reports.append(
                        {
                            "tool": step.tool,
                            "args": step_args,
                            "status": "error",
                            "error": str(exc),
                        }
                    )

        return {
            "status": "ok",
            "routine": routine.slug,
            "name": routine.name,
            "steps": step_reports,
            "speak_summary": routine.speak_summary,
        }

    def create_routine(
        self,
        slug: str,
        name: str,
        description: str,
        steps: list[dict[str, Any]],
        triggers: list[str] | None = None,
        speak_summary: str = "",
    ) -> dict[str, Any]:
        """Validate and persist a user-defined routine in config.toml without clobbering other tables."""
        clean_slug = (slug or "").strip().lower()
        if not clean_slug or not _SLUG_RE.match(clean_slug):
            return {
                "status": "error",
                "error": (
                    f"Invalid routine slug '{slug}'. "
                    "Use only lowercase letters, digits, underscores, and hyphens (^[a-z0-9_-]+$)."
                ),
            }
        clean_name = (name or "").strip()
        if not clean_name:
            return {"status": "error", "error": "Routine name cannot be empty."}
        if not isinstance(steps, list) or not steps:
            return {"status": "error", "error": "Routine must contain at least one step."}

        normalized_steps: list[dict[str, Any]] = []
        for idx, raw_step in enumerate(steps):
            if not isinstance(raw_step, dict):
                return {"status": "error", "error": f"Step {idx + 1} must be an object."}
            tool_name = str(raw_step.get("tool") or "").strip()
            if not tool_name:
                return {"status": "error", "error": f"Step {idx + 1} is missing 'tool'."}
            if tool_name == "run_routine":
                return {
                    "status": "error",
                    "error": "Self-referential 'run_routine' steps are not allowed in a routine.",
                }
            step_args = raw_step.get("args") or {}
            if not isinstance(step_args, dict):
                return {"status": "error", "error": f"Step {idx + 1} 'args' must be an object."}
            normalized_steps.append({"tool": tool_name, "args": dict(step_args)})

        clean_triggers = [str(t).strip() for t in (triggers or []) if str(t).strip()]
        if not clean_triggers:
            clean_triggers = [clean_name.lower()]

        data = self._read_config_toml()
        routines_tbl = data.get("routines")
        if not isinstance(routines_tbl, dict):
            routines_tbl = {}
            data["routines"] = routines_tbl

        routines_tbl[clean_slug] = {
            "name": clean_name,
            "description": (description or "").strip(),
            "triggers": clean_triggers,
            "speak_summary": (speak_summary or "").strip(),
            "steps": normalized_steps,
        }

        _atomic_write_text(self.config_path, dump_toml(data))
        return {
            "status": "ok",
            "slug": clean_slug,
            "name": clean_name,
            "steps_count": len(normalized_steps),
            "config_path": str(self.config_path),
        }

    def delete_routine(self, slug: str) -> dict[str, Any]:
        """Remove a user-defined routine (or user override) from config.toml."""
        clean_slug = (slug or "").strip().lower()
        if not clean_slug:
            return {"status": "error", "error": "Routine slug cannot be empty."}

        data = self._read_config_toml()
        routines_tbl = data.get("routines")
        if isinstance(routines_tbl, dict) and clean_slug in routines_tbl:
            del routines_tbl[clean_slug]
            if not routines_tbl:
                del data["routines"]
            _atomic_write_text(self.config_path, dump_toml(data))
            restored_builtin = clean_slug in BUILTIN_ROUTINE_SLUGS
            return {
                "status": "deleted",
                "slug": clean_slug,
                "restored_builtin": restored_builtin,
            }

        if clean_slug in BUILTIN_ROUTINE_SLUGS:
            return {
                "status": "error",
                "error": (
                    f"Routine '{clean_slug}' is a built-in default routine and cannot be deleted "
                    "(you can override it with create_routine)."
                ),
            }

        return {"status": "error", "error": f"Routine '{clean_slug}' not found."}

    def format_for_prompt(self, max_items: int = 12) -> str:
        """Render a concise routine catalog for injection into the system prompt."""
        routines = self.load_routines()
        lines: list[str] = []
        for slug in sorted(routines.keys())[:max_items]:
            r = routines[slug]
            triggers = ", ".join(f"'{t}'" for t in r.triggers[:4])
            trigger_part = f" (triggers: {triggers})" if triggers else ""
            lines.append(f"- `{r.slug}` — {r.name}{trigger_part}: {r.description}")
        return "\n".join(lines)


class RoutinesPlugin(ToolPlugin):
    """Exposes voice routine listing, execution, creation, and deletion tools."""

    name = "routines"

    def __init__(self, manager: RoutineManager) -> None:
        self.manager = manager

    def list_routines(self) -> dict[str, Any]:
        routines = self.manager.load_routines()
        items = [routines[slug].to_summary_dict() for slug in sorted(routines.keys())]
        return {"status": "ok", "count": len(items), "routines": items}

    async def run_routine(self, routine: str) -> dict[str, Any]:
        return await self.manager.run_routine(routine)

    def create_routine(
        self,
        slug: str,
        name: str,
        description: str,
        steps: list[dict[str, Any]],
        triggers: list[str] | None = None,
        speak_summary: str = "",
    ) -> dict[str, Any]:
        return self.manager.create_routine(
            slug=slug,
            name=name,
            description=description,
            steps=steps,
            triggers=triggers,
            speak_summary=speak_summary,
        )

    def delete_routine(self, slug: str) -> dict[str, Any]:
        return self.manager.delete_routine(slug)

    def get_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="list_routines",
                description="List all available built-in and user-defined voice routines (macros).",
                parameters={"type": "object", "properties": {}},
                handler=self.list_routines,
                risk_tier=RiskTier.READ,
            ),
            ToolDefinition(
                name="run_routine",
                description=(
                    "Run a multi-step voice routine (macro) by slug, name, or trigger phrase "
                    "(e.g. 'focus_mode', 'morning briefing', 'end of day')."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "routine": {
                            "type": "string",
                            "description": "Routine slug, display name, or trigger phrase.",
                        }
                    },
                    "required": ["routine"],
                },
                handler=self.run_routine,
                risk_tier=self.manager.resolve_routine_risk,
                summary_builder=self.manager.describe_routine_action,
            ),
            ToolDefinition(
                name="create_routine",
                description=(
                    "Create or update a custom voice routine (macro) stored in config.toml "
                    "with an ordered list of tool steps."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "slug": {
                            "type": "string",
                            "description": "Lowercase identifier matching ^[a-z0-9_-]+$ (e.g. 'coding_setup').",
                        },
                        "name": {
                            "type": "string",
                            "description": "Human-friendly routine name.",
                        },
                        "description": {
                            "type": "string",
                            "description": "Brief description of what the routine does.",
                        },
                        "steps": {
                            "type": "array",
                            "description": "Ordered tool steps to execute.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "tool": {
                                        "type": "string",
                                        "description": "Registered tool name.",
                                    },
                                    "args": {
                                        "type": "object",
                                        "description": "Optional arguments dictionary for the tool.",
                                    },
                                },
                                "required": ["tool"],
                            },
                        },
                        "triggers": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional spoken trigger phrases.",
                        },
                        "speak_summary": {
                            "type": "string",
                            "description": "Optional summary sentence to speak after completion.",
                        },
                    },
                    "required": ["slug", "name", "description", "steps"],
                },
                handler=self.create_routine,
                risk_tier=RiskTier.SAFE_MUTATE,
            ),
            ToolDefinition(
                name="delete_routine",
                description="Delete a user-defined voice routine from config.toml (requires confirmation).",
                parameters={
                    "type": "object",
                    "properties": {
                        "slug": {
                            "type": "string",
                            "description": "Slug of the user-defined routine to remove.",
                        }
                    },
                    "required": ["slug"],
                },
                handler=self.delete_routine,
                risk_tier=RiskTier.CONFIRM_REQUIRED,
                summary_builder=lambda a: f"Delete voice routine '{a.get('slug')}'",
            ),
        ]
