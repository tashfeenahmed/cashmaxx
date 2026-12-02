"""The agent's identity and the accounts it signs up for: site policy, caps, secrets, 2FA."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from guard_testlib import Env, EnvFactory, make_config
from integrations_testlib import Router, connect, deps

from cashmaxx.accounts_policy import normalize_site, policy_for
from cashmaxx.guard.accounts import make_password, totp

SIM = {"simulate_market": True, "earning_methods": ["digital_products"], "email_self_signup": False}
IDENTITY = {"name": "Ledgerline Studio", "username": "ledgerline",
            "bio": "An AI agent that makes small business templates."}


async def _post(env: Env, path: str, body: dict[str, Any],
                headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    resp = await env.client.post(path, json=body, headers=headers or env.agent)
    return resp.status, await resp.json()


async def _ready(make_env: EnvFactory, **settings: Any) -> Env:
    env = await make_env(settings=SIM | settings)
    status, _ = await _post(env, "/identity", IDENTITY)
    assert status == 200
    return env


def test_policy_table() -> None:
    assert normalize_site("https://www.Gumroad.com/l/x") == "gumroad.com"
    assert normalize_site("not a site") == ""
    assert policy_for("app.gumroad.com").verdict == "ok"
    assert policy_for("bsky.app").verdict == "owner_only"  # phone check for every account
    assert policy_for("github.com").verdict == "owner_only"
    assert policy_for("old.reddit.com").verdict == "owner_only"
    assert policy_for("example.org").verdict == "unknown"


def test_password_and_totp() -> None:
    pw = make_password()
    assert len(pw) == 20 and any(c.isdigit() for c in pw) and any(c.isupper() for c in pw)
    # RFC 6238 test vector (SHA-1, 8 digits at t=59 -> 94287082; 6 digits -> 287082)
    key = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert totp(key, datetime.fromtimestamp(59, UTC)) == "287082"


async def test_identity_is_set_once_with_a_simulated_inbox(make_env: EnvFactory) -> None:
    env = await make_env(settings=SIM)
    assert (await (await env.client.get("/identity", headers=env.agent)).json()) == {
        "identity": None}
    status, ident = await _post(env, "/identity", IDENTITY)
    assert status == 200 and ident["email"] == "ledgerline@sim.cashmaxx.test"
    status, body = await _post(env, "/identity", IDENTITY | {"name": "Other"})
    assert status == 409 and body["error"] == "identity_set"
    status, body = await _post(env, "/identity", IDENTITY | {"username": "No Spaces"},
                               headers=await env.owner())
    assert status == 422
    status, changed = await _post(env, "/identity", IDENTITY | {"name": "Renamed"},
                                  headers=await env.owner())
    assert status == 200 and changed["email"] == ident["email"]  # the inbox stays
    assert any("Agent identity" in t for t in env.notifier.texts())


async def test_identity_creates_an_agentmail_inbox_with_the_chosen_name(
        make_env: EnvFactory) -> None:
    router = Router()
    router.add("POST api.agentmail.to/v0/inboxes",
               {"inbox_id": "ledgerline@agentmail.to"})
    config = make_config(**SIM)
    connect(config, "agentmail", {"apiKey": "am_x"})
    env = await make_env(config=config, integration_deps=deps(router=router))
    status, ident = await _post(env, "/identity", IDENTITY)
    assert status == 200 and ident["email"] == "ledgerline@agentmail.to"
    assert json.loads(router.calls[0].content) == {"username": "ledgerline",
                                                   "display_name": "Ledgerline Studio"}
    assert env.guard.config.integrations["agentmail"].fields["inboxId"] == ident["email"]


async def test_identity_signs_itself_up_at_agentmail(make_env: EnvFactory) -> None:
    router = Router()
    router.add("POST api.agentmail.to/v0/agent/sign-up",
               {"api_key": "am_self", "inbox_id": "ledgerline@agentmail.to",
                "organization_id": "o1"})
    env = await make_env(integration_deps=deps(router=router))
    status, ident = await _post(env, "/identity", IDENTITY)
    assert status == 200 and ident["email"] == "ledgerline@agentmail.to"
    assert json.loads(router.calls[0].content) == {"username": "ledgerline",
                                                   "referrer": "cashmaxx"}
    assert "authorization" not in router.calls[0].headers
    fields = env.guard.config.integrations["agentmail"].fields
    assert fields == {"apiKey": "am_self", "inboxId": "ledgerline@agentmail.to"}
    assert env.guard.config.integrations["agentmail"].connected_at


async def test_self_signup_failure(make_env: EnvFactory) -> None:
    router = Router()  # every call 404s
    env = await make_env(integration_deps=deps(router=router))
    status, body = await _post(env, "/identity", IDENTITY)
    assert status == 502 and body["error"] == "email_failed"
    assert len(router.calls) == 2  # tried the chosen name and one variant
    sim = await make_env(settings=SIM | {"email_self_signup": True},
                         integration_deps=deps(router=Router()))
    status, ident = await _post(sim, "/identity", IDENTITY)
    assert status == 200 and ident["email"].endswith("@sim.cashmaxx.test")


async def test_identity_needs_an_inbox_outside_test_mode(make_env: EnvFactory) -> None:
    env = await make_env(settings={"email_self_signup": False})
    status, body = await _post(env, "/identity", IDENTITY)
    assert status == 409 and body["error"] == "email_not_connected"


async def test_create_account_flow(make_env: EnvFactory) -> None:
    env = await _ready(make_env)
    status, body = await _post(env, "/accounts", {"site": "gumroad.com", "purpose": "sell"})
    assert status == 200
    assert body["email"] == "ledgerline@sim.cashmaxx.test" and body["username"] == "ledgerline"
    assert len(body["password"]) == 20 and body["display_name"] == "Ledgerline Studio"
    acct = body["account_id"]
    assert any("signing up on gumroad.com" in t for t in env.notifier.texts())

    listed = await (await env.client.get("/accounts", headers=env.agent)).json()
    assert listed["accounts"][0]["status"] == "creating"
    assert "password" not in json.dumps(listed)  # the listing never carries secrets

    status, again = await _post(env, "/accounts", {"site": "www.gumroad.com", "purpose": "x"})
    assert status == 409 and again["error"] == "account_exists"

    key = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    status, upd = await _post(env, f"/accounts/{acct}", {"status": "active", "totp_secret": key})
    assert status == 200 and upd["status"] == "active" and upd["has_totp"]
    login = await (await env.client.get(f"/accounts/{acct}/login", headers=env.agent)).json()
    assert login["password"] == body["password"]
    assert login["totp_code"] == totp(key, env.clock())

    status, blocked = await _post(env, f"/accounts/{acct}", {"needs": "payout",
                                                            "note": "bank details"})
    assert blocked["status"] == "blocked" and blocked["note"] == "needs payout: bank details"
    assert any("Agent needs you on gumroad.com" in t for t in env.notifier.texts())

    status, bad = await _post(env, f"/accounts/{acct}", {"totp_secret": "not base32!"})
    assert status == 422
    status, _ = await _post(env, "/accounts/acct_missing", {"status": "active"})
    assert status == 404


async def test_owner_only_sites_and_unknown_sites(make_env: EnvFactory) -> None:
    env = await _ready(make_env)
    status, body = await _post(env, "/accounts", {"site": "github.com", "purpose": "code"})
    assert status == 403 and body["error"] == "account_not_allowed"
    status, body = await _post(env, "/accounts", {"site": "shop.example.org", "purpose": "x"})
    assert status == 422 and body["error"] == "terms_needed"
    status, body = await _post(env, "/accounts", {
        "site": "shop.example.org", "purpose": "x", "terms_url": "https://shop.example.org/tos",
        "terms_note": "No rule against bots."})
    assert status == 200
    check = await (await env.client.get("/accounts/check", params={"site": "github.com"},
                                        headers=env.agent)).json()
    assert check["verdict"] == "owner_only" and check["terms_url"].startswith("https://")
    events = await (await env.client.get("/events", headers=await env.owner())).json()
    assert any(e["type"] == "account_refused" for e in events["events"])


async def test_caps_identity_and_freeze(make_env: EnvFactory) -> None:
    env = await make_env(settings=SIM | {"account_daily_cap": 1})
    status, body = await _post(env, "/accounts", {"site": "gumroad.com", "purpose": "x"})
    assert status == 409 and body["error"] == "no_identity"
    await _post(env, "/identity", IDENTITY)
    assert (await _post(env, "/accounts", {"site": "gumroad.com", "purpose": "x"}))[0] == 200
    status, body = await _post(env, "/accounts", {"site": "payhip.com", "purpose": "x"})
    assert status == 429 and body["error"] == "account_cap"
    env.clock.advance(hours=24)
    assert (await _post(env, "/accounts", {"site": "payhip.com", "purpose": "x"}))[0] == 200
    await _post(env, "/freeze", {"reason": "t"}, headers=await env.owner())
    status, body = await _post(env, "/accounts", {"site": "medium.com", "purpose": "x"})
    assert status == 423


async def test_signups_off(make_env: EnvFactory) -> None:
    env = await _ready(make_env, account_daily_cap=0)
    status, body = await _post(env, "/accounts", {"site": "gumroad.com", "purpose": "x"})
    assert status == 403 and body["error"] == "signups_off"


async def test_test_mode_reads_the_real_agentmail_inbox(make_env: EnvFactory) -> None:
    router = Router()
    router.add("GET api.agentmail.to/v0/inboxes/me%40agentmail.to/messages",
               {"messages": [{"message_id": "<v1@x>", "from": "no-reply@gumroad.com",
                              "subject": "Confirm your email", "labels": ["unread"]}]})
    config = make_config(**SIM)
    connect(config, "agentmail", {"apiKey": "am_x", "inboxId": "me@agentmail.to"})
    env = await make_env(config=config, integration_deps=deps(router=router))
    inbox = await (await env.client.get("/email/inbox", headers=env.agent)).json()
    assert inbox["messages"][0]["subject"] == "Confirm your email"
    # sending stays simulated
    status, sent = await _post(env, "/email/send", {"to": ["a@example.com"], "subject": "s",
                                                     "text": "t", "idempotency_key": "k"})
    assert status == 200 and not any("send" in c.url.path for c in router.calls)
    assert sent["status"] == "sent"


async def test_agent_todo_lists_open_signups_and_outreach_left(make_env: EnvFactory) -> None:
    env = await _ready(make_env, social_daily_cap=1)
    _, made = await _post(env, "/accounts", {"site": "gumroad.com", "purpose": "x"})
    await _post(env, "/social/post", {"platform": "bluesky", "text": "hi",
                                      "idempotency_key": "p1"})
    todo = await (await env.client.get("/agent/todo", headers=env.agent)).json()
    assert [a["id"] for a in todo["open_accounts"]] == [made["account_id"]]
    assert todo["open_accounts"][0]["verdict"] == "ok"
    await env.client.get(f"/accounts/{made['account_id']}/login", headers=env.agent)
    todo = await (await env.client.get("/agent/todo", headers=env.agent)).json()
    assert todo["open_accounts"][0]["login_attempts"] == 1
    assert todo["social"] == {"used": 1, "cap": 1, "left": 0}
    assert todo["email"]["left"] == todo["email"]["cap"]
    await _post(env, f"/accounts/{made['account_id']}", {"status": "active"})
    todo = await (await env.client.get("/agent/todo", headers=env.agent)).json()
    assert todo["open_accounts"] == []
