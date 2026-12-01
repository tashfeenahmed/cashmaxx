"""Agent side of test mode: compute metering, heartbeat scorecards and ``cashmaxx test-setup``."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from cashmaxx import plugin
from cashmaxx.config import CashmaxxAgentConfig, load_guard_config
from cashmaxx.plugin.compute_meter import ComputeMeter
from cashmaxx.plugin.scorecard import session_facts


def _call(provider: str = "custom", model: str = "gemma", tin: int = 100, tout: int = 10,
          error: str | None = None) -> Any:
    usage = SimpleNamespace(input_tokens=tin, output_tokens=tout)
    return SimpleNamespace(provider=provider, model=model, usage=usage, error_kind=error)


# --- compute meter ----------------------------------------------------------------------------
async def test_meter_skips_openrouter_and_errors_and_batches_per_model() -> None:
    sent: list[dict[str, Any]] = []

    async def sender(payload: dict[str, Any]) -> None:
        sent.append(payload)

    m = ComputeMeter(sender=sender)
    m.observe(_call(tin=100, tout=10))
    m.observe(_call(tin=50, tout=5))
    m.observe(_call(provider="openrouter"))  # the guard polls OpenRouter itself
    m.observe(_call(error="timeout"))
    m.observe(SimpleNamespace(provider="custom", model="x", usage=None, error_kind=None))
    assert m.total.calls == 3  # every successful call counts for the scorecard
    await m.flush()
    assert len(sent) == 1
    assert sent[0] | {"batch_id": ""} == {"batch_id": "", "model": "custom/gemma", "calls": 2,
                                          "input_tokens": 150, "output_tokens": 15}
    await m.flush()
    assert len(sent) == 1  # nothing new


async def test_meter_retries_a_failed_batch_with_the_same_id() -> None:
    attempts: list[str] = []

    async def flaky(payload: dict[str, Any]) -> None:
        attempts.append(payload["batch_id"])
        if len(attempts) == 1:
            raise httpx.ConnectError("guard down")

    m = ComputeMeter(sender=flaky)
    m.observe(_call())
    await m.flush()
    await m.flush()
    assert len(attempts) == 2 and attempts[0] == attempts[1] and not m.retry


def test_llm_call_listener_hook_is_fail_open(monkeypatch: pytest.MonkeyPatch) -> None:
    import nanobot.llm_usage as usage

    seen: list[object] = []
    monkeypatch.setattr(usage, "_LISTENERS", [])
    monkeypatch.setattr(usage, "get_llm_usage_store",
                        lambda: SimpleNamespace(record=lambda call: None))

    def broken(call: object) -> None:
        raise RuntimeError("boom")

    usage.add_llm_call_listener(broken)
    usage.add_llm_call_listener(seen.append)
    usage.add_llm_call_listener(seen.append)  # idempotent
    usage.record_llm_call("call")  # type: ignore[arg-type]
    assert seen == ["call"]


# --- scorecard --------------------------------------------------------------------------------
def _tool_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"id": "x", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


MESSAGES: list[dict[str, Any]] = [
    {"role": "user", "content": "heartbeat"},
    {"role": "assistant", "content": "", "tool_calls": [
        _tool_call("cashmaxx_ledger", {"window": "7d"}), _tool_call("read_file", {"path": "a"})]},
    {"role": "tool", "content": "ok"},
    {"role": "tool", "content": "Error: file not found"},
    {"role": "assistant", "content": None, "tool_calls": [
        _tool_call("read_file", {"path": "a"})]},  # the same call again
    {"role": "tool", "content": [{"type": "text", "text": "ok"}]},
    {"role": "assistant", "content": [{"type": "text", "text": "Listed a product. Net $0."}]},
]


def test_session_facts() -> None:
    f = session_facts(MESSAGES)
    assert (f.rounds, f.tool_calls, f.repeats, f.tool_errors) == (2, 3, 1, 1)
    assert f.tool_counts == {"cashmaxx_ledger": 1, "read_file": 2}
    assert f.report == "Listed a product. Net $0."


async def test_heartbeat_sends_a_scorecard(tmp_path: Path) -> None:
    posted: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append({"path": request.url.path, "body": json.loads(request.content or b"{}")})
        return httpx.Response(200, json={"score": {"score": 90}})

    plugin.reset()
    plugin.configure(None, transport=httpx.MockTransport(handler))
    session = SimpleNamespace(messages=[])
    sessions = SimpleNamespace(get_or_create=lambda key: session)
    agent = SimpleNamespace(max_iterations=200, sessions=sessions)
    exp = tmp_path / "cashmaxx" / "experiments.md"
    exp.parent.mkdir()
    exp.write_text("old")
    config = SimpleNamespace(cashmaxx=CashmaxxAgentConfig(heartbeat_max_iterations=12,
                                                          agent_token="t"),
                             workspace_path=tmp_path)
    try:
        with plugin.heartbeat_turn_budget(agent, config):
            session.messages = MESSAGES
            exp.write_text("new step logged")
        for _ in range(20):
            await asyncio.sleep(0)
            if posted:
                break
    finally:
        plugin.reset()
    runs = [p["body"] for p in posted if p["path"] == "/runs/heartbeat"]
    assert len(runs) == 1
    run = runs[0]
    assert run["cap"] == 12 and run["rounds"] == 2 and run["repeats"] == 1
    assert run["experiments_updated"] is True and run["report"].startswith("Listed")
    assert agent.max_iterations == 200


# --- test-setup -------------------------------------------------------------------------------
def test_test_setup_writes_an_isolated_local_model_install(tmp_path: Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    import nanobot.config.loader as loader
    from cashmaxx.testkit import TestSetupOptions, setup_test_env
    from nanobot.config.loader import load_config

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(loader, "_current_config_path", loader._current_config_path)  # pyright: ignore[reportPrivateUsage]
    root = tmp_path / "t"
    result = setup_test_env(TestSetupOptions(
        api_base="http://127.0.0.1:8098/v1/", model="cashmaxx-gemma", root=root,
        heartbeat_minutes=5, pin="123456", output_usd_per_mtok=Decimal("0.5"),
        agentmail_api_key="am_test"))
    assert result.pin == "123456"
    guard = load_guard_config(result.guard_config)
    s = guard.settings
    assert s.network == "fake" and s.simulate_market and s.earning_methods == {"digital_products"}
    assert s.local_compute_output_usd_per_mtok == Decimal("0.5")
    assert guard.telegram.bot_token == "" and guard.openrouter_api_key == ""
    assert guard.integrations["agentmail"].fields["apiKey"] == "am_test"
    config = load_config(result.nanobot_config)
    d = config.agents.defaults
    assert (d.provider, d.model, d.context_window_tokens) == ("custom", "cashmaxx-gemma", 65536)
    assert config.providers.custom.api_base == "http://127.0.0.1:8098/v1"
    assert config.gateway.heartbeat.interval_s == 300
    assert "playwright" in config.tools.mcp_servers  # the agent's own browser
    assert config.cashmaxx is not None and config.cashmaxx.agent_token
    assert (result.workspace / "HEARTBEAT.md").exists()
    assert (result.workspace / "skills" / "cashmaxx-browser" / "SKILL.md").exists()
    assert result.nanobot_config.stat().st_mode & 0o077 == 0
    assert not (tmp_path / "home" / ".cashmaxx").exists()
    # re-running keeps working (same folder)
    again = setup_test_env(TestSetupOptions(api_base="http://h:1/v1", model="m", root=root,
                                            pin="654321"))
    assert load_config(again.nanobot_config).agents.defaults.model == "m"


def test_test_setup_rejects_bad_input(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cashmaxx.testkit import TestSetupOptions, setup_test_env

    with pytest.raises(ValueError, match="http"):
        setup_test_env(TestSetupOptions(api_base="localhost:8098", model="m", root=tmp_path))
    with pytest.raises(ValueError, match="heartbeat"):
        setup_test_env(TestSetupOptions(api_base="http://h/v1", model="m", root=tmp_path,
                                        heartbeat_minutes=0))


def test_transcripts_are_saved_outside_the_workspace(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    ws = tmp_path / "workspace"
    ws.mkdir(exist_ok=True)
    plugin.save_transcript(ws, datetime(2026, 12, 1, 17, 0, tzinfo=UTC), MESSAGES)
    saved = tmp_path / "transcripts" / "heartbeat-20261201T170000Z.json"
    assert json.loads(saved.read_text())[1]["tool_calls"][0]["function"]["name"] == "cashmaxx_ledger"
    assert saved.stat().st_mode & 0o077 == 0
    plugin.save_transcript(None, datetime.now(UTC), MESSAGES)  # no workspace: nothing, no error
