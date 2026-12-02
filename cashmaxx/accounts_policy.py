"""Which sites the agent may sign up to by itself, from each site's own terms (checked Dec 2026).

The guard refuses ``POST /accounts`` for ``owner_only`` sites: their terms forbid accounts made
by bots or automated means, or allow automation only through an approved API. The owner creates
those accounts by hand if they want them. ``ok`` sites allow it, with the conditions in ``note``.
Sites not listed are allowed, but the agent must read the terms first and say what they say.

Shared by the guard (enforcement) and the agent tools (``check``); do not copy it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

Verdict = Literal["ok", "owner_only", "unknown"]


@dataclass(frozen=True)
class SitePolicy:
    site: str
    verdict: Verdict
    note: str
    terms_url: str = ""

    def to_json(self) -> dict[str, str]:
        return {"site": self.site, "verdict": self.verdict, "note": self.note,
                "terms_url": self.terms_url}


_POLICIES: tuple[SitePolicy, ...] = (
    SitePolicy("bsky.app", "owner_only",
               "Bluesky (bsky.social) needs a phone number and SMS code for every new account, "
               "and the agent has no phone. The owner can make the account by hand and connect "
               "it as an integration; then use cashmaxx_social_post.",
               "https://bsky.social/about/support/community-guidelines"),
    SitePolicy("gumroad.com", "ok",
               "No ban on agent sign-ups found. No false identity; one account per real brand. "
               "Payouts need the owner's real identity: hand that step to the owner.",
               "https://gumroad.com/terms"),
    SitePolicy("payhip.com", "ok",
               "No ban on agent sign-ups found. Payout set-up needs the owner: hand it over.",
               "https://payhip.com/terms"),
    SitePolicy("ko-fi.com", "ok",
               "Terms not verified. Read them first. Payouts (PayPal/Stripe) need the owner.",
               "https://more.ko-fi.com/terms"),
    SitePolicy("medium.com", "ok",
               "Accounts are fine; automated bulk actions (follows, claps, comments) are spam. "
               "Write real articles only.",
               "https://policy.medium.com/medium-rules-30e5502c4eb4"),
    SitePolicy("substack.com", "ok",
               "Accounts are fine; no scraping and no inauthentic activity. Say an AI agent "
               "writes the newsletter.",
               "https://substack.com/tos"),
    SitePolicy("fiverr.com", "ok",
               "No ban on agent sign-ups found; mass messaging and fake identities are banned. "
               "Selling needs identity checks by the owner.",
               "https://www.fiverr.com/legal-portal/legal-terms/terms-of-service"),
    SitePolicy("github.com", "owner_only",
               "GitHub terms: accounts registered by bots or other automated methods are not "
               "permitted. The owner may make one machine account by hand.",
               "https://docs.github.com/en/site-policy/github-terms/github-terms-of-service"),
    SitePolicy("x.com", "owner_only",
               "X bans scripting its website; automated accounts must use the API, carry the "
               "automated label and be linked to a human's account. The owner sets this up.",
               "https://help.x.com/en/rules-and-policies/x-automation"),
    SitePolicy("twitter.com", "owner_only", "Same as x.com.",
               "https://help.x.com/en/rules-and-policies/x-automation"),
    SitePolicy("reddit.com", "owner_only",
               "Reddit needs approval before bots or AI agents use it, and asks suspected bots "
               "to prove they are human. The owner sets this up.",
               "https://support.reddithelp.com/hc/en-us/articles/42728983564564"),
    SitePolicy("producthunt.com", "owner_only",
               "Product Hunt profiles must be a real individual; bots are banned.",
               "https://help.producthunt.com/en/articles/3615694"),
    SitePolicy("lemonsqueezy.com", "owner_only",
               "Lemon Squeezy terms ban bots and other automated processes.",
               "https://www.lemonsqueezy.com/terms"),
    SitePolicy("etsy.com", "owner_only",
               "Etsy allows automation only through its API with written permission.",
               "https://www.etsy.com/legal/api"),
    SitePolicy("upwork.com", "owner_only",
               "Upwork bots need an approved API key; other automation leads to bans.",
               "https://support.upwork.com/hc/en-us/articles/43342677368467"),
    SitePolicy("stripe.com", "owner_only",
               "Payment accounts need the owner's legal identity. Cashmaxx uses the owner's "
               "Stripe key instead.", "https://stripe.com/legal/ssa"),
    SitePolicy("paypal.com", "owner_only",
               "Payment accounts need the owner's legal identity.",
               "https://www.paypal.com/legalhub/home"),
    SitePolicy("google.com", "owner_only",
               "Google accounts need phone checks and ban automated creation.",
               "https://policies.google.com/terms"),
    SitePolicy("facebook.com", "owner_only",
               "Meta bans accounts made by automated means and fake accounts.",
               "https://www.facebook.com/terms.php"),
    SitePolicy("instagram.com", "owner_only",
               "Meta bans accounts made by automated means.",
               "https://help.instagram.com/581066165581870"),
    SitePolicy("linkedin.com", "owner_only",
               "LinkedIn bans bots and accounts that are not a real person.",
               "https://www.linkedin.com/legal/user-agreement"),
    SitePolicy("tiktok.com", "owner_only",
               "TikTok bans accounts made by automated means.",
               "https://www.tiktok.com/legal/terms-of-service"),
)

_BY_SITE = {p.site: p for p in _POLICIES}


def normalize_site(value: str) -> str:
    """``https://www.Gumroad.com/x`` -> ``gumroad.com``. Empty when it is not a host name."""
    raw = value.strip().lower()
    if not raw:
        return ""
    host = urlsplit(raw if "://" in raw else f"https://{raw}").hostname or ""
    host = host.rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    if "." not in host or not all(part for part in host.split(".")):
        return ""
    return host


def policy_for(site: str) -> SitePolicy:
    host = normalize_site(site)
    parts = host.split(".")
    for i in range(len(parts) - 1):  # app.gumroad.com -> gumroad.com
        found = _BY_SITE.get(".".join(parts[i:]))
        if found is not None:
            return found
    return SitePolicy(host, "unknown",
                      "Not in Cashmaxx's list. Read the site's terms first. Sign up only if they "
                      "do not ban bots or automated sign-ups, and give the terms URL.")


def all_policies() -> list[SitePolicy]:
    return list(_POLICIES)
