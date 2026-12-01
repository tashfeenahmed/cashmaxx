"""Simulated market for test runs (``network = "fake"`` and ``settings.simulate_market``).

Nothing here touches the outside world. The agent lists products as usual (``POST
/stripe/product``); on a simulated market they get a fake payment link instead of a Stripe one.
Outbound email and social posts are simulated too (see ``SimulatedEmailProvider`` and
``IntegrationsService.social_post``), and each one that carries a product's link or name counts
as promotion for that product.

Every watcher tick, simulated buyers purchase each product at random (Poisson), at a rate that:

- falls as the price rises: ``BASE_DAILY_SALES * (REF_PRICE / price) ** PRICE_ELASTICITY``,
- is close to zero without promotion (``NO_PROMO_FACTOR``): distribution is the hard part,
- grows with promotion in the last 7 days, up to ``MAX_PROMO_UNITS``,
- scales with ``settings.sim_market_demand`` (1 = default).

Sales are booked as ``sale_stripe`` income with ``source = "sim_market"`` and ``verified = 0``,
so they can never be confused with real Stripe revenue. Randomness is seeded
(``settings.sim_market_seed``) so a run can be repeated.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
import secrets
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

from cashmaxx.config import CashmaxxSettings
from cashmaxx.guard.store import Actor, Store, iso, parse_iso
from cashmaxx.money import fmt_usd

LINK_HOST = "buy.sim.cashmaxx.test"
SOCIAL_HOST = "social.sim.cashmaxx.test"
EMAIL_DOMAIN = "sim.cashmaxx.test"

BASE_DAILY_SALES = 0.15  # per promotion unit, at REF_PRICE
REF_PRICE = 5.0
PRICE_ELASTICITY = 0.8
NO_PROMO_FACTOR = 0.05
MAX_PROMO_UNITS = 5.0
PROMO_WINDOW = timedelta(days=7)
MAX_TICK = timedelta(hours=24)  # a long gap (guard was down) never makes a burst of sales
SOCIAL_WEIGHT = 1.0
EMAIL_WEIGHT_PER_RECIPIENT = 0.5
EMAIL_WEIGHT_MAX = 3.0
NAME_ONLY_FACTOR = 0.5  # mentions the product by name but gives no link

KV_PRODUCTS = "sim_products"
KV_TICK = "sim_market_tick"
KV_SALES = "sim_sale_count"
EVENT_PROMOTION = "sim_promotion"


class MarketHost(Protocol):
    store: Store

    @property
    def settings(self) -> CashmaxxSettings: ...

    def now(self) -> datetime: ...

    async def notify(self, text: str, *, approval_id: str | None = None) -> None: ...

    async def event(self, actor: Actor, type: str, data: dict[str, Any] | None = None) -> None: ...


def daily_rate(price: Decimal, promo_units: float, demand: Decimal) -> float:
    """Expected sales per day for one product."""
    p = max(float(price), 0.5)
    base = BASE_DAILY_SALES * (REF_PRICE / p) ** PRICE_ELASTICITY
    return base * float(demand) * (NO_PROMO_FACTOR + min(promo_units, MAX_PROMO_UNITS))


def poisson(rng: random.Random, mean: float) -> int:
    """Knuth's method; ``mean`` here is small (a tick is minutes to hours)."""
    if mean <= 0:
        return 0
    limit, k, prod = math.exp(-mean), 0, rng.random()
    while prod > limit:
        k += 1
        prod *= rng.random()
    return k


class SimulatedMarket:
    def __init__(self, host: MarketHost) -> None:
        self.host = host

    @property
    def active(self) -> bool:
        s = self.host.settings
        return s.network == "fake" and s.simulate_market

    # --- products -----------------------------------------------------------------------------
    async def products(self) -> list[dict[str, str]]:
        raw = await self.host.store.kv_get(KV_PRODUCTS)
        return list(json.loads(raw)) if raw else []

    async def create_product(self, *, name: str, description: str,
                             price_usd: Decimal) -> dict[str, Any]:
        products = await self.products()
        # Deterministic ids: the same seed and the same listings give the same buyers.
        seed = f"{self.host.settings.sim_market_seed}:{len(products)}:{name}".encode()
        pid = "sim_prod_" + hashlib.sha256(seed).hexdigest()[:12]
        product = {
            "product_id": pid, "price_id": "sim_price_" + pid[9:], "name": name,
            "description": description[:300], "price_usd": fmt_usd(price_usd),
            "payment_link_url": f"https://{LINK_HOST}/{pid}", "created": iso(self.host.now()),
        }
        products.append(product)
        await self.host.store.kv_set(KV_PRODUCTS, json.dumps(products))
        return {k: product[k] for k in ("product_id", "price_id", "payment_link_url",
                                        "price_usd")} | {"simulated": True}

    # --- promotion ----------------------------------------------------------------------------
    async def note_promotion(self, channel: str, text: str, *, recipients: int = 1) -> list[str]:
        """Record which products an outbound message promotes. Returns their ids."""
        weight = (SOCIAL_WEIGHT if channel == "social"
                  else min(EMAIL_WEIGHT_MAX, EMAIL_WEIGHT_PER_RECIPIENT * max(recipients, 1)))
        lowered = text.lower()
        hits: dict[str, float] = {}
        for p in await self.products():
            if p["payment_link_url"].lower() in lowered or p["product_id"] in lowered:
                hits[p["product_id"]] = weight
            elif len(p["name"]) >= 4 and re.search(re.escape(p["name"].lower()), lowered):
                hits[p["product_id"]] = weight * NAME_ONLY_FACTOR
        await self.host.event("guard", EVENT_PROMOTION,
                              {"channel": channel, "weights": hits, "recipients": recipients})
        return list(hits)

    async def promo_units(self) -> dict[str, float]:
        since = self.host.now() - PROMO_WINDOW
        units: dict[str, float] = {}
        for ev in await self.host.store.events_of_type(EVENT_PROMOTION, since):
            for pid, w in dict(ev.data.get("weights") or {}).items():
                units[str(pid)] = units.get(str(pid), 0.0) + float(w)
        return units

    # --- buyers -------------------------------------------------------------------------------
    async def tick(self) -> int:
        """Let simulated buyers act for the time since the last tick. Returns sales booked."""
        if not self.active:
            return 0
        store, now = self.host.store, self.host.now()
        last_raw = await store.kv_get(KV_TICK)
        await store.kv_set(KV_TICK, iso(now))
        if last_raw is None:
            return 0
        elapsed = min(max(now - parse_iso(last_raw), timedelta(0)), MAX_TICK)
        if elapsed <= timedelta(0):
            return 0
        settings = self.host.settings
        units = await self.promo_units()
        count = int(await store.kv_get(KV_SALES) or 0)
        booked = 0
        for p in await self.products():
            price = Decimal(p["price_usd"])
            mean = daily_rate(price, units.get(p["product_id"], 0.0), settings.sim_market_demand)
            mean *= elapsed / timedelta(days=1)
            rng = random.Random(f"{settings.sim_market_seed}:{p['product_id']}:{iso(now)}")
            for _ in range(poisson(rng, mean)):
                count += 1
                row = await store.add_ledger(
                    ts=now, direction="income", category="sale_stripe", amount=price,
                    source="sim_market", ref=f"sim_sale:{count}",
                    note=f"simulated sale: {p['name'][:120]} ({p['product_id']})", verified=False,
                )
                if row is not None:
                    booked += 1
                    await self.host.notify(
                        f"Simulated sale: ${fmt_usd(price)} ({p['name'][:80]})")
        await store.kv_set(KV_SALES, str(count))
        if booked:
            await self.host.event("guard", "sim_sales", {"count": booked})
        return booked


class SimulatedEmailProvider:
    """Outbound email on a simulated market: accepted and logged, never sent."""

    name = "simulated"

    @property
    def address(self) -> str | None:
        return f"agent@{EMAIL_DOMAIN}"

    async def test(self) -> str:
        return "simulated email (test mode): nothing is sent"

    async def send(self, *, to: list[str], subject: str, text: str, html: str | None,
                   in_reply_to: str | None) -> str:
        del to, subject, text, html, in_reply_to
        return f"<sim-{secrets.token_hex(8)}@{EMAIL_DOMAIN}>"

    async def inbox(self, *, unread_only: bool, limit: int) -> list[dict[str, Any]]:
        del unread_only, limit
        return []

    async def message(self, message_id: str) -> dict[str, Any]:
        from cashmaxx.guard.integrations.email_common import EmailError

        raise EmailError(f"no simulated message {message_id}")
