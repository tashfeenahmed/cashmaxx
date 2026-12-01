"""Identity and account tools against the fake guard."""

from __future__ import annotations

from cmx_plugin_testlib import FakeGuard

from cashmaxx.plugin import tools as t
from nanobot.agent.tools.base import ToolResult


def _is_error(result: object) -> bool:
    return isinstance(result, ToolResult) and result.is_error


async def test_identity_show_and_set(fake_guard: FakeGuard) -> None:
    fake_guard.set("GET", "/identity", {"identity": None})
    assert "No identity yet" in await t.IdentityTool().execute(action="show")
    assert _is_error(await t.IdentityTool().execute(action="set", name="X"))
    fake_guard.set("POST", "/identity", {"name": "Ledgerline Studio", "username": "ledgerline",
                                         "bio": "AI agent", "email": "ledgerline@agentmail.to"})
    out = await t.IdentityTool().execute(action="set", name="Ledgerline Studio",
                                         username="ledgerline", bio="AI agent")
    assert "ledgerline@agentmail.to" in out
    assert fake_guard.last_json() == {"name": "Ledgerline Studio", "username": "ledgerline",
                                      "bio": "AI agent"}


async def test_account_create_gives_the_details(fake_guard: FakeGuard) -> None:
    fake_guard.set("POST", "/accounts", {
        "account_id": "acct_1", "site": "gumroad.com", "username": "ledgerline",
        "email": "ledgerline@agentmail.to", "display_name": "Ledgerline Studio", "bio": "b",
        "password": "Pw-123456789abcdefgh", "policy_note": "ok"})
    out = await t.AccountTool().execute(action="create", site="gumroad.com", purpose="sell")
    assert "password: Pw-123456789abcdefgh" in out and "acct_1" in out
    assert fake_guard.last_json() == {"site": "gumroad.com", "purpose": "sell"}
    assert _is_error(await t.AccountTool().execute(action="create", site="gumroad.com"))


async def test_account_refusal_hint(fake_guard: FakeGuard) -> None:
    fake_guard.set("POST", "/accounts", {"error": "account_not_allowed", "message": "no"},
                   status=403)
    out = await t.AccountTool().execute(action="create", site="github.com", purpose="x")
    assert _is_error(out) and "Do not sign up there" in str(out)


async def test_account_check_list_update_login(fake_guard: FakeGuard) -> None:
    fake_guard.set("GET", "/accounts/check", {"site": "github.com", "verdict": "owner_only",
                                              "note": "bots banned", "terms_url": "https://t",
                                              "existing": []})
    assert "NOT allowed" in await t.AccountTool().execute(action="check", site="github.com")
    fake_guard.set("GET", "/accounts", {"identity": None, "accounts": [
        {"id": "acct_1", "site": "gumroad.com", "username": "l", "status": "active"}]})
    assert "gumroad.com as l [active]" in await t.AccountTool().execute(action="list")
    fake_guard.set("POST", "/accounts/acct_1", {"id": "acct_1", "site": "gumroad.com",
                                                "username": "l", "status": "blocked",
                                                "note": "needs captcha"})
    out = await t.AccountTool().execute(action="update", account_id="acct_1", needs="captcha")
    assert "owner was told" in out and fake_guard.last_json() == {"needs": "captcha"}
    fake_guard.set("GET", "/accounts/acct_1/login", {"site": "gumroad.com", "username": "l",
                                                     "email": "e", "password": "p",
                                                     "totp_code": "123456", "totp_valid_s": 12})
    assert "2FA code: 123456" in await t.AccountTool().execute(action="login",
                                                               account_id="acct_1")
    assert _is_error(await t.AccountTool().execute(action="update", account_id="acct_1"))
