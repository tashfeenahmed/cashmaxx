"""Non-interactive test setup: ``cashmaxx test-setup``.

Builds a separate, self-contained Cashmaxx install for test runs, without touching the owner's
real ``~/.nanobot`` or ``~/.cashmaxx``:

- ``<root>/guard/guard.json``: network ``fake``, simulated market on, no Telegram, no keys;
- ``<root>/nanobot/config.json``: the agent on an OpenAI-compatible endpoint (a local model),
  a short heartbeat, and the guard URL + agent token;
- ``<root>/workspace``: the mission, rules and skills, as onboarding writes them;
- optionally the agent's own browser (local Playwright) and a real AgentMail inbox, so it can
  make accounts on real sites. Money, outbound email and social posts stay simulated.

Nothing here talks to the network. The owner PIN (for approvals in the WebUI or the CLI) is
returned so the caller can print it once.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from cashmaxx.config import (
    DEFAULT_GUARD_PORT,
    EarningMethod,
    load_guard_config,
    save_guard_config,
)

DEFAULT_ROOT = Path("~/.cashmaxx-test")
LOCAL_API_KEY = "local"  # OpenAI-compatible local servers ignore it, but nanobot wants one


@dataclass
class TestSetupOptions:
    api_base: str
    model: str
    root: Path = DEFAULT_ROOT
    context_window: int = 65536
    max_tokens: int = 4096
    budget_usd: Decimal = Decimal("50")
    heartbeat_minutes: int = 10
    heartbeat_max_iterations: int = 20
    earning_methods: set[EarningMethod] = field(default_factory=lambda: {"digital_products"})
    input_usd_per_mtok: Decimal = Decimal("0.10")
    output_usd_per_mtok: Decimal = Decimal("0.40")
    market_demand: Decimal = Decimal("1")
    market_seed: int = 7
    guard_port: int = DEFAULT_GUARD_PORT
    gateway_port: int = 18790
    pin: str | None = None
    force: bool = False
    browser: bool = True  # local Playwright with its own profile, for research and sign-ups
    agentmail_api_key: str = ""  # a real inbox, so the agent can confirm its sign-ups


@dataclass
class TestSetup:
    root: Path
    guard_config: Path
    nanobot_config: Path
    workspace: Path
    pin: str

    def commands(self) -> list[str]:
        return [
            f"cashmaxx guard --guard-config {self.guard_config}",
            f"nanobot gateway -c {self.nanobot_config}",
            f"cashmaxx report -c {self.nanobot_config}",
        ]


def setup_test_env(opts: TestSetupOptions) -> TestSetup:
    from cashmaxx.onboarding import (
        OnboardAnswers,
        budget_for,
        generate_agent_token,
        write_everything,
    )
    from nanobot.config.loader import load_config, save_config, set_config_path
    from nanobot.config.schema import Config

    if opts.heartbeat_minutes < 1:
        raise ValueError("heartbeat_minutes must be at least 1")
    if not opts.api_base.startswith(("http://", "https://")):
        raise ValueError("api_base must be an http(s) URL")
    root = opts.root.expanduser().resolve()
    guard_path = root / "guard" / "guard.json"
    nanobot_path = root / "nanobot" / "config.json"
    workspace = root / "workspace"
    for d in (guard_path.parent, nanobot_path.parent, workspace):
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
    set_config_path(nanobot_path)

    config = load_config(nanobot_path) if nanobot_path.exists() else Config()
    config.agents.defaults.workspace = str(workspace)
    pin = opts.pin or f"{secrets.randbelow(10**6):06d}"
    budget, per_tx, daily = budget_for("custom", opts.budget_usd)
    answers = OnboardAnswers(
        budget_usd=budget, per_tx_approval_usd=per_tx, daily_cap_usd=daily, network="fake",
        model=opts.model, earning_methods=set(opts.earning_methods), owner_pin=pin,
        agent_token=generate_agent_token(), guard_port=opts.guard_port,
        email_provider="none", hosting_enabled=False,
        integrations={"agentmail": {"apiKey": opts.agentmail_api_key}}
        if opts.agentmail_api_key else {},
        agent_integrations={"browser": {"provider": "playwright"}} if opts.browser else {},
    )
    write_everything(answers, config, nanobot_config_path=nanobot_path, guard_path=guard_path,
                     force_workspace=opts.force)

    guard_cfg = load_guard_config(guard_path)
    guard_cfg.settings = guard_cfg.settings.model_copy(update={
        "simulate_market": True,
        "sim_market_seed": opts.market_seed,
        "sim_market_demand": opts.market_demand,
        "local_compute_input_usd_per_mtok": opts.input_usd_per_mtok,
        "local_compute_output_usd_per_mtok": opts.output_usd_per_mtok,
    })
    guard_cfg.settings = type(guard_cfg.settings).model_validate(guard_cfg.settings.model_dump())
    save_guard_config(guard_cfg, guard_path)

    # Point the agent at the local model instead of OpenRouter (onboarding's default).
    config = load_config(nanobot_path)
    custom = config.providers.custom
    custom.api_base = opts.api_base.rstrip("/")
    custom.api_key = LOCAL_API_KEY
    defaults = config.agents.defaults
    defaults.provider = "custom"
    defaults.model = opts.model
    defaults.model_preset = None
    defaults.context_window_tokens = opts.context_window
    defaults.max_tokens = opts.max_tokens
    defaults.fallback_models = []
    config.gateway.port = opts.gateway_port
    config.gateway.heartbeat.enabled = True
    config.gateway.heartbeat.interval_s = opts.heartbeat_minutes * 60
    if config.cashmaxx is not None:
        config.cashmaxx.heartbeat_max_iterations = opts.heartbeat_max_iterations
    save_config(config, nanobot_path)
    nanobot_path.chmod(0o600)
    # Onboarding cannot ask the (not yet running) guard what is connected, so it leaves the
    # integration skills out; here we know.
    from cashmaxx.plugin.workspace import install_workspace

    install_workspace(workspace, guard_cfg.settings, integrations={
        "browser": opts.browser, "agentmail": bool(opts.agentmail_api_key),
        "gmail": False, "bluesky": False, "x": False, "reddit": False, "hosting": False})
    return TestSetup(root=root, guard_config=guard_path, nanobot_config=nanobot_path,
                     workspace=workspace, pin=pin)
