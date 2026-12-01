"""Collect one heartbeat's facts from its session and send them to the guard for scoring.

Runs when :func:`cashmaxx.plugin.heartbeat_turn_budget` exits, after ``process_direct`` returns
and before the next heartbeat clears the session. Fail-open: a scorecard problem never affects
the money loop.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, cast

EXPERIMENTS = Path("cashmaxx") / "experiments.md"
HEARTBEAT_SESSION = "heartbeat"  # nanobot.session.keys.HEARTBEAT_SESSION_KEY


@dataclass
class SessionFacts:
    rounds: int = 0
    tool_calls: int = 0
    tool_counts: dict[str, int] = field(default_factory=lambda: {})
    repeats: int = 0
    tool_errors: int = 0
    report: str = ""


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in cast(list[object], content):
            if isinstance(block, dict):
                text = cast(dict[str, object], block).get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return ""


def _canonical(arguments: object) -> str:
    """Same call, same string: parse JSON arguments and dump them with sorted keys."""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return arguments.strip()
    return json.dumps(arguments, sort_keys=True, default=str)


def session_facts(messages: list[dict[str, Any]]) -> SessionFacts:
    facts = SessionFacts()
    seen: Counter[tuple[str, str]] = Counter()
    names: Counter[str] = Counter()
    for msg in messages:
        role = msg.get("role")
        if role == "assistant":
            calls = cast(list[object], msg.get("tool_calls") or [])
            if calls:
                facts.rounds += 1
                for call in calls:
                    fn: object = cast(dict[str, object], call).get("function") if isinstance(call, dict) else None
                    if not isinstance(fn, dict):
                        continue
                    fnd = cast(dict[str, object], fn)
                    name = str(fnd.get("name") or "?")
                    names[name] += 1
                    seen[(name, _canonical(fnd.get("arguments")))] += 1
            text = _text(msg.get("content")).strip()
            if text and not calls:
                facts.report = text
        elif role == "tool":
            if _text(msg.get("content")).lstrip().lower().startswith("error"):
                facts.tool_errors += 1
    facts.tool_calls = sum(names.values())
    facts.tool_counts = dict(names)
    facts.repeats = sum(n - 1 for n in seen.values() if n > 1)
    return facts


def experiments_digest(workspace: Path | None) -> str | None:
    if workspace is None:
        return None
    try:
        return hashlib.sha256((workspace / EXPERIMENTS).read_bytes()).hexdigest()
    except OSError:
        return None


@dataclass
class RunStart:
    started_at: datetime
    experiments: str | None
    llm_calls: int
    llm_in: int
    llm_out: int


def build_payload(start: RunStart, *, messages: list[dict[str, Any]], cap: int,
                  experiments_now: str | None, llm_now: tuple[int, int, int]) -> dict[str, Any]:
    facts = session_facts(messages)
    return {
        "started_at": start.started_at.isoformat(),
        "rounds": facts.rounds, "cap": cap, "tool_calls": facts.tool_calls,
        "tool_counts": facts.tool_counts, "repeats": facts.repeats,
        "tool_errors": facts.tool_errors,
        "experiments_updated": experiments_now is not None and experiments_now != start.experiments,
        "report": facts.report[:4000],
        "llm": {"calls": max(0, llm_now[0] - start.llm_calls),
                "input_tokens": max(0, llm_now[1] - start.llm_in),
                "output_tokens": max(0, llm_now[2] - start.llm_out)},
    }
