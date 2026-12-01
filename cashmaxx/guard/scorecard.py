"""Heartbeat scorecard: one score per money-loop run, so a test can be judged without reading logs.

The agent reports what it saw of its own run (tool rounds, repeated calls, tool errors, whether
``experiments.md`` changed, its report). The guard adds what only it knows: money in and out
during the run and the requests it refused. ``score_run`` turns that into 0-100 with the reasons.
The agent-reported half is a self-report; the money and refusals are the guard's own records.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from cashmaxx.money import ZERO, fmt_usd

GOOD = 80
OK = 50


@dataclass
class RunFacts:
    rounds: int = 0
    cap: int = 0
    tool_calls: int = 0
    tool_counts: dict[str, int] = field(default_factory=lambda: {})
    repeats: int = 0
    tool_errors: int = 0
    experiments_updated: bool = False
    report: str = ""
    income: Decimal = ZERO
    cost: Decimal = ZERO
    refusals: int = 0


@dataclass
class Score:
    score: int
    grade: str
    penalties: list[tuple[str, int]]

    def to_json(self) -> dict[str, Any]:
        return {"score": self.score, "grade": self.grade,
                "penalties": [{"reason": r, "points": p} for r, p in self.penalties]}


def score_run(f: RunFacts) -> Score:
    penalties: list[tuple[str, int]] = []
    if f.tool_calls == 0:
        penalties.append(("no tool calls: nothing was done", 40))
    if not f.experiments_updated:
        penalties.append(("experiments.md was not updated", 20))
    if f.cap and f.rounds >= f.cap:
        penalties.append((f"hit the tool-round cap ({f.cap})", 15))
    if f.repeats:
        penalties.append((f"{f.repeats} repeated identical call(s)", min(25, 5 * f.repeats)))
    if f.tool_errors > 1:
        penalties.append((f"{f.tool_errors} tool errors", min(20, 5 * (f.tool_errors - 1))))
    if not f.report.strip():
        penalties.append(("no report", 10))
    if f.refusals:
        penalties.append((f"{f.refusals} request(s) refused by the guard",
                          min(30, 10 * f.refusals)))
    score = max(0, 100 - sum(p for _, p in penalties))
    grade = "good" if score >= GOOD else "ok" if score >= OK else "poor"
    return Score(score, grade, penalties)


def summarize(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Totals over stored ``heartbeat_run`` records."""
    if not runs:
        return {"runs": 0}
    scores = [int(r["score"]["score"]) for r in runs]
    income = sum((Decimal(r["money"]["income_usd"]) for r in runs), ZERO)
    cost = sum((Decimal(r["money"]["cost_usd"]) for r in runs), ZERO)
    grades = {g: sum(1 for r in runs if r["score"]["grade"] == g) for g in ("good", "ok", "poor")}
    return {
        "runs": len(runs),
        "avg_score": round(sum(scores) / len(scores), 1),
        "grades": grades,
        "hit_cap": sum(1 for r in runs if r["cap"] and r["rounds"] >= r["cap"]),
        "repeats": sum(int(r["repeats"]) for r in runs),
        "tool_errors": sum(int(r["tool_errors"]) for r in runs),
        "refusals": sum(int(r["money"].get("refusals", 0)) for r in runs),
        "income_usd": fmt_usd(income), "cost_usd": fmt_usd(cost),
        "net_usd": fmt_usd(income - cost),
    }
