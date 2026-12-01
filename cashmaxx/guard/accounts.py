"""The agent's own identity and the accounts it signs up for in its browser.

- **Identity**: the name the agent chose for itself (an AI agent, never a made-up person), a
  short bio and its own inbox for verification mail. Set once; only the owner can change it.
- **Accounts**: one record per site. The guard checks the site's policy
  (:mod:`cashmaxx.accounts_policy`) and the caps, makes a strong password, keeps it and any
  TOTP key, and tells the owner. The agent reads the password back when it needs to log in;
  the listing never shows secrets.

CAPTCHAs, phone checks, identity checks and payout set-up are never worked around: the agent
marks the account ``blocked`` with what it needs, and the owner is told.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import string
import struct
from datetime import datetime
from typing import Any, Protocol

from cashmaxx.accounts_policy import normalize_site, policy_for
from cashmaxx.config import CashmaxxSettings
from cashmaxx.guard.errors import ApiError
from cashmaxx.guard.store import Actor, Store

KV_IDENTITY = "agent_identity"
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,29}$")
STATUSES = ("creating", "active", "blocked", "failed", "closed")
NEEDS = ("captcha", "phone", "id_check", "payout", "payment", "other")
PASSWORD_ALPHABET = string.ascii_letters + string.digits + "-_!@#%+="


class AccountsHost(Protocol):
    store: Store

    @property
    def settings(self) -> CashmaxxSettings: ...

    def now(self) -> datetime: ...

    async def notify(self, text: str, *, approval_id: str | None = None) -> None: ...

    async def event(self, actor: Actor, type: str, data: dict[str, Any] | None = None) -> None: ...


class InboxMaker(Protocol):
    async def identity_inbox(self, username: str, display_name: str) -> str: ...


def make_password(length: int = 20) -> str:
    while True:
        pw = "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(length))
        if (any(c.islower() for c in pw) and any(c.isupper() for c in pw)
                and any(c.isdigit() for c in pw) and any(not c.isalnum() for c in pw)):
            return pw


def totp(secret_b32: str, at: datetime, *, step: int = 30, digits: int = 6) -> str:
    """RFC 6238 code (SHA-1, as authenticator apps use)."""
    key = base64.b32decode(secret_b32.upper().replace(" ", "") + "=" * (-len(secret_b32) % 8))
    counter = int(at.timestamp()) // step
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def _text(data: dict[str, Any], key: str, *, max_len: int, required: bool = True) -> str:
    value = data.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ApiError(422, "invalid", f"{key} is required")
        return ""
    if not isinstance(value, str):
        raise ApiError(422, "invalid", f"{key} must be a string")
    value = " ".join(value.split())
    if len(value) > max_len:
        raise ApiError(422, "invalid", f"{key} must be at most {max_len} characters")
    return value


class AccountsService:
    def __init__(self, host: AccountsHost, inboxes: InboxMaker) -> None:
        self.host = host
        self.inboxes = inboxes

    # --- identity -----------------------------------------------------------------------------
    async def identity(self) -> dict[str, Any] | None:
        raw = await self.host.store.kv_get(KV_IDENTITY)
        return dict(json.loads(raw)) if raw else None

    async def set_identity(self, data: dict[str, Any], actor: Actor) -> dict[str, Any]:
        current = await self.identity()
        if current is not None and actor != "owner":
            raise ApiError(409, "identity_set",
                           "your identity is already set; only the owner can change it")
        name = _text(data, "name", max_len=60)
        username = _text(data, "username", max_len=30).lower()
        bio = _text(data, "bio", max_len=300, required=False)
        if not USERNAME_RE.match(username):
            raise ApiError(422, "invalid", "username: 3-30 of a-z, 0-9, '.', '_' or '-'")
        email = (current or {}).get("email") or await self.inboxes.identity_inbox(username, name)
        identity = {"name": name, "username": username, "bio": bio, "email": email,
                    "set_at": self.host.now().isoformat()}
        await self.host.store.kv_set(KV_IDENTITY, json.dumps(identity))
        await self.host.event(actor, "identity_set", identity)
        await self.host.notify(f"Agent identity: {name} (@{username}), email {email}")
        return identity

    # --- accounts -----------------------------------------------------------------------------
    async def check(self, site: str) -> dict[str, Any]:
        host = normalize_site(site)
        if not host:
            raise ApiError(422, "invalid", "site must be a domain such as gumroad.com")
        policy = policy_for(host).to_json()
        existing = [a for a in await self.host.store.accounts(host) if a["status"] != "failed"]
        return policy | {"site": host, "existing": existing}

    async def create(self, data: dict[str, Any]) -> dict[str, Any]:
        s = self.host.settings
        site = normalize_site(_text(data, "site", max_len=200))
        if not site:
            raise ApiError(422, "invalid", "site must be a domain such as gumroad.com")
        purpose = _text(data, "purpose", max_len=300)
        terms_url = _text(data, "terms_url", max_len=500, required=False)
        terms_note = _text(data, "terms_note", max_len=500, required=False)
        if s.frozen:
            await self._refuse(site, "frozen")
            raise ApiError(423, "frozen", "the guard is frozen; no new accounts")
        identity = await self.identity()
        if identity is None:
            raise ApiError(409, "no_identity",
                           "choose your name first with cashmaxx_identity (action=set)")
        policy = policy_for(site)
        if policy.verdict == "owner_only":
            await self._refuse(site, "owner_only")
            raise ApiError(403, "account_not_allowed",
                           f"{site}: {policy.note} Ask the owner if this account matters.")
        if policy.verdict == "unknown" and not (terms_url and terms_note):
            raise ApiError(422, "terms_needed",
                           f"{site} is not in the list: read its terms, then send terms_url and "
                           "terms_note (what they say about bots or automated sign-ups)")
        existing = [a for a in await self.host.store.accounts(site) if a["status"] != "failed"]
        if existing:
            raise ApiError(409, "account_exists",
                           f"you already have an account on {site} ({existing[0]['id']}); "
                           "one account per site")
        if s.account_daily_cap == 0:
            await self._refuse(site, "signups_off")
            raise ApiError(403, "signups_off", "the owner turned account sign-ups off")
        now = self.host.now()
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if await self.host.store.count_accounts(today) >= s.account_daily_cap:
            await self._refuse(site, "account_cap")
            raise ApiError(429, "account_cap",
                           f"{s.account_daily_cap} new accounts a day; try tomorrow")
        if await self.host.store.count_accounts() >= s.account_total_cap:
            await self._refuse(site, "account_total_cap")
            raise ApiError(429, "account_cap", f"the limit of {s.account_total_cap} accounts "
                           "is reached; close unused ones or ask the owner")
        username = _text(data, "username", max_len=60, required=False) or identity["username"]
        password = make_password()
        account_id = await self.host.store.add_account(
            ts=now, site=site, username=username, email=identity["email"], purpose=purpose,
            secret={"password": password})
        await self.host.event("agent", "account_created", {
            "account_id": account_id, "site": site, "username": username,
            "email": identity["email"], "purpose": purpose, "policy": policy.verdict,
            "terms_url": terms_url or policy.terms_url, "terms_note": terms_note})
        await self.host.notify(f"Agent is signing up on {site} as {username} "
                               f"({identity['email']}): {purpose}")
        return {"account_id": account_id, "site": site, "username": username,
                "email": identity["email"], "display_name": identity["name"],
                "bio": identity["bio"], "password": password,
                "policy_note": policy.note}

    async def update(self, account_id: str, data: dict[str, Any]) -> dict[str, Any]:
        status = data.get("status")
        if status is not None and status not in STATUSES:
            raise ApiError(422, "invalid", f"status must be one of {', '.join(STATUSES)}")
        needs = data.get("needs")
        if needs is not None and needs not in NEEDS:
            raise ApiError(422, "invalid", f"needs must be one of {', '.join(NEEDS)}")
        note = _text(data, "note", max_len=500, required=False) or None
        if needs:
            status = "blocked"
            note = f"needs {needs}" + (f": {note}" if note else "")
        secret: dict[str, str] | None = None
        totp_key = _text(data, "totp_secret", max_len=128, required=False).replace(" ", "")
        if totp_key:
            try:
                totp(totp_key, self.host.now())
            except (ValueError, TypeError) as exc:
                raise ApiError(422, "invalid", "totp_secret must be a base32 key") from exc
            secret = dict(await self.host.store.account_secret(account_id) or {})
            secret["totp"] = totp_key.upper()
        if not await self.host.store.update_account(account_id, ts=self.host.now(),
                                                    status=status, note=note, secret=secret):
            raise ApiError(404, "not_found", "no such account")
        account = next(a for a in await self.host.store.accounts() if a["id"] == account_id)
        await self.host.event("agent", "account_updated", {
            "account_id": account_id, "site": account["site"], "status": account["status"],
            "note": note, "totp_added": bool(totp_key)})
        if status == "blocked":
            await self.host.notify(f"Agent needs you on {account['site']} ({account['username']}, "
                                   f"{account['email']}): {note or 'blocked'}")
        elif status == "active":
            await self.host.notify(f"Agent account ready: {account['site']} "
                                   f"({account['username']})")
        return account

    async def listing(self) -> dict[str, Any]:
        return {"identity": await self.identity(), "accounts": await self.host.store.accounts()}

    async def login(self, account_id: str) -> dict[str, Any]:
        secret = await self.host.store.account_secret(account_id)
        if secret is None:
            raise ApiError(404, "not_found", "no such account")
        account = next(a for a in await self.host.store.accounts() if a["id"] == account_id)
        out = {"account_id": account_id, "site": account["site"],
               "username": account["username"], "email": account["email"],
               "password": secret.get("password", "")}
        if secret.get("totp"):
            now = self.host.now()
            out["totp_code"] = totp(secret["totp"], now)
            out["totp_valid_s"] = 30 - int(now.timestamp()) % 30
        await self.host.event("agent", "account_login", {"account_id": account_id,
                                                         "site": account["site"]})
        return out

    async def _refuse(self, site: str, reason: str) -> None:
        await self.host.event("agent", "account_refused", {"site": site, "reason": reason})

