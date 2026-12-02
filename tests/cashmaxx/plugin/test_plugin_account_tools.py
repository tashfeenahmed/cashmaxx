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


async def test_ledger_starts_with_the_todo(fake_guard: FakeGuard) -> None:
    fake_guard.set("GET", "/ledger", {"income": "0", "costs": "0", "net": "0", "entries": []})
    fake_guard.set("GET", "/agent/todo", {
        "open_accounts": [{"id": "acct_1", "site": "bsky.app", "username": "a",
                           "status": "creating", "ts": "2026-12-01T22:58:27Z"},
                          {"id": "acct_2", "site": "payhip.com", "status": "blocked",
                           "note": "needs captcha"}],
        "social": {"used": 3, "cap": 3, "left": 0}, "email": {"used": 0, "cap": 20, "left": 20}})
    out = await t.LedgerTool().execute(window="7d")
    assert "UNFINISHED SIGN-UP: bsky.app" in out and "Waiting for the owner: payhip.com" in out
    assert "Social posts left today: 0 of 3. None left" in out
    assert "Email recipients left today: 20 of 20." in out


async def test_todo_closes_owner_only_and_repeated_signups(fake_guard: FakeGuard) -> None:
    fake_guard.set("GET", "/ledger", {"income": "0", "costs": "0", "net": "0", "entries": []})
    fake_guard.set("GET", "/agent/todo", {"open_accounts": [
        {"id": "acct_1", "site": "bsky.app", "status": "creating", "verdict": "owner_only",
         "login_attempts": 0},
        {"id": "acct_2", "site": "medium.com", "status": "creating", "verdict": "ok",
         "login_attempts": 2}]})
    out = await t.LedgerTool().execute(window="7d")
    assert "CLOSE THIS SIGN-UP: bsky.app" in out and "status=failed" in out
    assert "GIVE UP THIS SIGN-UP: medium.com" in out
    assert "UNFINISHED SIGN-UP" not in out
