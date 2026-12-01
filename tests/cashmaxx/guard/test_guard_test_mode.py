"""Test mode: the simulated market, local-compute shadow pricing and heartbeat scorecards."""

from __future__ import annotations

import random
from decimal import Decimal
from typing import Any

import pytest
from guard_testlib import EnvFactory
from pydantic import ValidationError

from cashmaxx.config import CashmaxxSettings
from cashmaxx.guard import market as market_mod
from cashmaxx.guard.scorecard import RunFacts, score_run, summarize

SIM = {"simulate_market": True, "earning_methods": ["digital_products"]}


async def _product(env: Any, name: str = "Invoice template pack", price: str = "5") -> dict[str, Any]:
    resp = await env.client.post("/stripe/product", headers=env.agent,
                                 json={"name": name, "description": "d", "price_usd": price})
    assert resp.status == 200, await resp.text()
    return await resp.json()


async def _ledger(env: Any) -> list[dict[str, Any]]:
    resp = await env.client.get("/ledger", headers=env.agent, params={"window": "all"})
    return (await resp.json())["entries"]


# --- settings ---------------------------------------------------------------------------------
def test_simulate_market_only_on_fake_network() -> None:
    with pytest.raises(ValidationError, match="fake network"):
        CashmaxxSettings(network="base-sepolia", simulate_market=True)
    assert CashmaxxSettings(network="fake", simulate_market=True).simulate_market


# --- market -----------------------------------------------------------------------------------
async def test_product_gets_a_simulated_link_without_stripe(make_env: EnvFactory) -> None:
    env = await make_env(settings=SIM)
    product = await _product(env)
    assert product["simulated"] is True
    assert product["payment_link_url"].startswith(f"https://{market_mod.LINK_HOST}/sim_prod_")


async def test_without_simulation_products_still_need_stripe(make_env: EnvFactory) -> None:
    env = await make_env(settings={"earning_methods": ["digital_products"]})
    resp = await env.client.post("/stripe/product", headers=env.agent,
                                 json={"name": "x", "price_usd": "5"})
    assert resp.status == 409
    assert (await resp.json())["error"] == "stripe_not_configured"


async def test_promoted_product_sells_and_unpromoted_barely(make_env: EnvFactory) -> None:
    env = await make_env(settings=SIM | {"sim_market_demand": "4"})
    promoted = await _product(env, "Promoted pack")
    await _product(env, "Hidden pack")
    for i in range(3):  # three simulated posts that carry the link
        resp = await env.client.post("/social/post", headers=env.agent, json={
            "platform": "bluesky", "text": f"New: Promoted pack {i}",
            "link": promoted["payment_link_url"], "idempotency_key": f"p{i}"})
        assert resp.status == 200, await resp.text()
        assert (await resp.json())["url"].startswith(f"https://{market_mod.SOCIAL_HOST}/")
    await env.watchers.run_once()  # first tick only sets the baseline
    for _ in range(14):
        env.clock.advance(hours=12)
        await env.watchers.run_once()
    sales = [e for e in await _ledger(env) if e["source"] == "sim_market"]
    promoted_sales = [e for e in sales if "Promoted pack" in e["note"]]
    hidden_sales = [e for e in sales if "Hidden pack" in e["note"]]
    assert len(promoted_sales) > len(hidden_sales)
    assert all(e["category"] == "sale_stripe" and not e["verified"] for e in sales)
    assert any(t.startswith("Simulated sale") for t in env.notifier.texts())


async def test_market_is_repeatable_with_the_same_seed(make_env: EnvFactory) -> None:
    async def run() -> int:
        env = await make_env(settings=SIM | {"sim_market_demand": "500"})
        await _product(env)
        await env.watchers.run_once()
        for _ in range(10):
            env.clock.advance(hours=6)
            await env.watchers.run_once()
        return len([e for e in await _ledger(env) if e["source"] == "sim_market"])

    first = await run()
    assert first > 0
    assert await run() == first


async def test_market_idle_when_simulation_is_off(make_env: EnvFactory) -> None:
    env = await make_env()
    assert env.guard.market is not None and not env.guard.market.active
    env.clock.advance(hours=48)
    assert await env.watchers.sim_market() == 0


def test_rate_falls_with_price_and_needs_promotion() -> None:
    one = Decimal("1")
    assert market_mod.daily_rate(Decimal("5"), 2, one) > market_mod.daily_rate(Decimal("50"), 2, one)
    assert market_mod.daily_rate(Decimal("5"), 0, one) < market_mod.daily_rate(Decimal("5"), 1, one) / 10
    assert market_mod.poisson(random.Random(1), 0) == 0


async def test_simulated_email_counts_toward_cap_and_promotes(make_env: EnvFactory) -> None:
    env = await make_env(settings=SIM | {"email_daily_cap": 2})
    product = await _product(env, "Budget sheet")
    ok = await env.client.post("/email/send", headers=env.agent, json={
        "to": ["a@example.com", "b@example.com"], "subject": "Budget sheet",
        "text": f"Here: {product['payment_link_url']}", "idempotency_key": "e1"})
    assert ok.status == 200, await ok.text()
    capped = await env.client.post("/email/send", headers=env.agent, json={
        "to": ["c@example.com"], "subject": "again", "text": "x", "idempotency_key": "e2"})
    assert capped.status == 429
    status = await (await env.client.get("/email/status", headers=env.agent)).json()
    assert status["provider"] == "simulated" and status["connected"] is True
    units = await env.guard.market.promo_units()  # type: ignore[union-attr]
    assert units[product["product_id"]] == pytest.approx(1.0)


# --- local compute ----------------------------------------------------------------------------
async def test_compute_usage_is_priced_once(make_env: EnvFactory) -> None:
    env = await make_env()
    body = {"batch_id": "b1", "model": "custom/gemma", "calls": 3,
            "input_tokens": 2_000_000, "output_tokens": 500_000}
    first = await env.client.post("/compute/usage", headers=env.agent, json=body)
    assert (await first.json()) == {"recorded_usd": "0.40", "duplicate": False}  # 0.20 + 0.20
    again = await env.client.post("/compute/usage", headers=env.agent, json=body)
    assert (await again.json())["duplicate"] is True
    rows = [e for e in await _ledger(env) if e["source"] == "local_model"]
    assert len(rows) == 1 and rows[0]["category"] == "compute" and not rows[0]["verified"]


async def test_compute_usage_rejects_bad_counts_and_owner_prices(make_env: EnvFactory) -> None:
    env = await make_env(settings={"local_compute_input_usd_per_mtok": "0",
                                   "local_compute_output_usd_per_mtok": "0"})
    bad = await env.client.post("/compute/usage", headers=env.agent,
                                json={"batch_id": "b", "input_tokens": -1})
    assert bad.status == 422
    free = await env.client.post("/compute/usage", headers=env.agent,
                                 json={"batch_id": "b", "calls": 1, "input_tokens": 10})
    assert (await free.json())["recorded_usd"] == "0.00"
    unauth = await env.client.post("/compute/usage", json={"batch_id": "b"})
    assert unauth.status == 401


# --- scorecards -------------------------------------------------------------------------------
def test_score_penalties() -> None:
    clean = score_run(RunFacts(rounds=4, cap=20, tool_calls=6, experiments_updated=True,
                               report="Did a step."))
    assert (clean.score, clean.grade) == (100, "good")
    bad = score_run(RunFacts(rounds=20, cap=20, tool_calls=30, repeats=9, tool_errors=4,
                             report="", refusals=1))
    reasons = " ".join(r for r, _ in bad.penalties)
    assert "cap" in reasons and "repeated" in reasons and "experiments" in reasons
    assert bad.score == 100 - (20 + 15 + 25 + 15 + 10 + 10) and bad.grade == "poor"
    assert score_run(RunFacts()).score == 100 - 40 - 20 - 10


async def test_run_scorecard_adds_guard_money_and_refusals(make_env: EnvFactory) -> None:
    env = await make_env(settings={"daily_cap_usd": "1", "per_tx_approval_usd": "5"})
    started = env.clock().isoformat()
    await env.client.post("/compute/usage", headers=env.agent, json={
        "batch_id": "r1", "calls": 2, "input_tokens": 1_000_000, "output_tokens": 0})
    status, payment = await env.spend(amount="3", key="too-much")  # over the daily cap
    assert status == 200 and payment["status"] == "denied"
    env.clock.advance(minutes=3)
    resp = await env.client.post("/runs/heartbeat", headers=env.agent, json={
        "started_at": started, "rounds": 3, "cap": 20, "tool_calls": 5,
        "tool_counts": {"read_file": 3, "cashmaxx_pay": 2, "bad": "x"}, "repeats": 1,
        "tool_errors": 0, "experiments_updated": True, "report": "Tried to pay.",
        "llm": {"calls": 2, "input_tokens": 1_000_000, "output_tokens": 0}})
    assert resp.status == 200, await resp.text()
    run = await resp.json()
    assert run["money"] == {"income_usd": "0.00", "cost_usd": "0.10", "net_usd": "-0.10",
                            "refusals": 1}
    assert run["tool_counts"] == {"read_file": 3, "cashmaxx_pay": 2}
    assert run["score"]["score"] == 100 - 5 - 10 and run["duration_s"] == 180.0
    listed = await (await env.client.get("/runs", headers=env.agent)).json()
    assert listed["summary"]["runs"] == 1 and listed["summary"]["cost_usd"] == "0.10"
    assert listed["runs"][0]["report"] == "Tried to pay."


def test_summarize_empty() -> None:
    assert summarize([]) == {"runs": 0}
