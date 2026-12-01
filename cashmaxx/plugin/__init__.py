"""Cashmaxx's nanobot plugin: tools, slash commands, WebUI proxy routes and workspace templates.

The agent side only knows ``CashmaxxAgentConfig`` (guard URL + agent token). Every call to the
guard goes through :class:`cashmaxx.guard.client.GuardClient`.

Tools are registered by nanobot's tool loader through the ``nanobot.tools`` entry points, while
the ``AgentLoop`` is being built. ``ToolContext.config`` is nanobot's ``ToolsConfig`` (not the root
config), so tools resolve the Cashmaxx config through :func:`resolve_agent_config`, which reads the
active nanobot config file. :func:`install` runs later in the gateway and pins the config that was
actually loaded, then registers the slash commands and the WebUI proxy routes.

This module stays import-light: ``nanobot.webui.ws_http`` imports ``webui_routes`` at start-up.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable, Generator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import httpx
from loguru import logger

from cashmaxx.config import CashmaxxAgentConfig
from cashmaxx.guard.client import GuardClient

if TYPE_CHECKING:
    from nanobot.agent.loop import AgentLoop
    from nanobot.config.schema import Config
    from nanobot.cron.service import CronService

__all__ = [
    "PluginState",
    "configure",
    "guard_client",
    "install",
    "kick_workspace_refresh",
    "reset",
    "resolve_agent_config",
    "state",
]


@dataclass
class PluginState:
    agent_config: CashmaxxAgentConfig | None = None
    workspace: Path | None = None
    # Test seam: an ``httpx.MockTransport`` used for every GuardClient the plugin builds.
    transport: httpx.AsyncBaseTransport | None = None
    installed: bool = False
    # nanobot's ``MCPProvider.reload`` for the running agent (found in ``install``), used after
    # agent-kind integration changes so MCP servers reconnect without a gateway restart.
    mcp_reload: Callable[[], Awaitable[dict[str, Any]]] | None = None
    # Re-render RULES.md and the integration skills from the guard at the next chance.
    refresh_pending: bool = False


state = PluginState()
_file_cache: dict[str, tuple[float, CashmaxxAgentConfig | None]] = {}


def configure(
    agent_config: CashmaxxAgentConfig | None,
    *,
    workspace: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Pin the agent config (and optionally a workspace / test transport)."""
    state.agent_config = agent_config
    if workspace is not None:
        state.workspace = workspace
    if transport is not None:
        state.transport = transport


def reset() -> None:
    """Forget all pinned state (tests)."""
    fresh = PluginState()
    state.agent_config = fresh.agent_config
    state.workspace = fresh.workspace
    state.transport = fresh.transport
    state.installed = fresh.installed
    state.mcp_reload = fresh.mcp_reload
    state.refresh_pending = fresh.refresh_pending
    _file_cache.clear()


def _read_agent_config_from_file(path: Path) -> CashmaxxAgentConfig | None:
    """Read ``cashmaxx`` from a nanobot config file without the loader's global side effects."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    cached = _file_cache.get(str(path))
    if cached is not None and cached[0] == mtime:
        return cached[1]
    result: CashmaxxAgentConfig | None = None
    try:
        from nanobot.config.loader import resolve_env_refs

        data: object = json.loads(path.read_text(encoding="utf-8"))
        raw: object = cast(dict[str, object], data).get("cashmaxx") if isinstance(data, dict) else None
        if isinstance(raw, dict):
            resolved = {
                str(key): resolve_env_refs(value)
                for key, value in cast(dict[object, object], raw).items()
            }
            result = CashmaxxAgentConfig.model_validate(resolved)
    except Exception as exc:  # malformed file or missing env var: Cashmaxx stays off
        logger.warning("cashmaxx: could not read agent config from {}: {}", path, exc)
        result = None
    _file_cache[str(path)] = (mtime, result)
    return result


def resolve_agent_config(ctx: Any = None) -> CashmaxxAgentConfig | None:
    """Return the active Cashmaxx agent config, or ``None`` when Cashmaxx is not configured."""
    if state.agent_config is not None:
        return state.agent_config
    direct = getattr(getattr(ctx, "config", None), "cashmaxx", None)
    if isinstance(direct, CashmaxxAgentConfig):
        return direct
    from nanobot.config.loader import get_config_path

    return _read_agent_config_from_file(get_config_path())


def guard_client(
    agent_config: CashmaxxAgentConfig,
    *,
    owner_session: str | None = None,
    use_agent_token: bool = True,
) -> GuardClient:
    """Build a GuardClient. Owner calls pass ``owner_session`` and ``use_agent_token=False``."""
    return GuardClient(
        agent_config.guard_url,
        agent_token=agent_config.agent_token if use_agent_token else None,
        owner_session=owner_session,
        timeout=agent_config.request_timeout_s,
        transport=state.transport,
    )


def _find_mcp_reload(agent_loop: Any) -> Callable[[], Awaitable[dict[str, Any]]] | None:
    """The gateway's ``MCPProvider.reload``, reached through its MCP readiness hook.

    The gateway hands the provider to the agent only as a hook, so we look for it there instead
    of adding another upstream touch point. ``None`` when not found (changes then need a restart).
    """
    from nanobot.agent.tools.mcp import MCPProvider

    hooks: object = getattr(agent_loop, "_extra_hooks", None)
    if not isinstance(hooks, list):
        return None
    for hook in cast(list[object], hooks):
        provider: object = getattr(hook, "_provider", None)
        if isinstance(provider, MCPProvider):
            return provider.reload
    return None


def reset_heartbeat_session(agent_loop: Any, key: str) -> None:
    """Start each money-loop heartbeat with an empty context.

    The loop's state lives in the ledger and ``cashmaxx/experiments.md``, which every run reads.
    Carrying old heartbeat replies forward made the model repeat stale beliefs and even re-report
    steps it did not take this run. The previous run's transcript stays until the next run.
    """
    try:
        sessions = agent_loop.sessions
        session = sessions.get_or_create(key)
        if session.messages:
            session.clear()
            sessions.save(session)
    except Exception as exc:  # never block the heartbeat over this
        logger.warning("cashmaxx: could not reset the heartbeat session: {}", exc)


@contextlib.contextmanager
def heartbeat_turn_budget(agent_loop: Any, config: Any) -> Generator[None]:
    """Cap the tool rounds of one money-loop heartbeat, then restore the agent's own limit.

    A local model once spent 40+ tool calls (10 minutes) on a single "one small step" run.
    At the cap, nanobot finalizes with one no-tools call, so the run still ends with a report.
    On exit the run's scorecard goes to the guard and pending compute usage is flushed.
    """
    agent_cfg = getattr(config, "cashmaxx", None)
    budget = getattr(agent_cfg, "heartbeat_max_iterations", None)
    previous = getattr(agent_loop, "max_iterations", None)
    capped = isinstance(budget, int) and isinstance(previous, int)
    cap = min(cast(int, previous), cast(int, budget)) if capped else 0
    start = _run_start(config)
    if capped:
        agent_loop.max_iterations = cap
    try:
        yield
    finally:
        if capped:
            agent_loop.max_iterations = previous
        _send_scorecard(agent_loop, config, start, cap)


TRANSCRIPTS_DIR = "transcripts"
MAX_TRANSCRIPTS = 500


def save_transcript(workspace: Path | None, started: datetime, messages: list[Any]) -> None:
    """Keep each heartbeat's full chat next to the workspace (not in it: the agent cannot read
    it back), because the next heartbeat clears the session. Best effort; never raises."""
    if workspace is None or not messages:
        return
    try:
        folder = workspace.parent / TRANSCRIPTS_DIR
        folder.mkdir(mode=0o700, exist_ok=True)
        path = folder / f"heartbeat-{started:%Y%m%dT%H%M%SZ}.json"
        path.write_text(json.dumps(messages, default=str, ensure_ascii=False, indent=1),
                        encoding="utf-8")
        path.chmod(0o600)
        old = sorted(folder.glob("heartbeat-*.json"))[:-MAX_TRANSCRIPTS]
        for stale in old:
            stale.unlink(missing_ok=True)
    except Exception as exc:
        logger.warning("cashmaxx: transcript not saved: {}", exc)


def _workspace(config: Any) -> Path | None:
    path = getattr(config, "workspace_path", None)
    return path if isinstance(path, Path) else state.workspace


def _run_start(config: Any) -> Any:
    try:
        from cashmaxx.plugin.compute_meter import meter
        from cashmaxx.plugin.scorecard import RunStart, experiments_digest

        snap = meter.snapshot()
        return RunStart(datetime.now(UTC), experiments_digest(_workspace(config)),
                        snap.calls, snap.input_tokens, snap.output_tokens)
    except Exception as exc:
        logger.warning("cashmaxx: scorecard start failed: {}", exc)
        return None


def _send_scorecard(agent_loop: Any, config: Any, start: Any, cap: int) -> None:
    """Build the run's scorecard now (the session is still there) and post it in the background."""
    if start is None:
        return
    agent_config = getattr(config, "cashmaxx", None)
    if not isinstance(agent_config, CashmaxxAgentConfig):
        return
    try:
        from cashmaxx.plugin.compute_meter import meter
        from cashmaxx.plugin.scorecard import HEARTBEAT_SESSION, build_payload, experiments_digest

        session = agent_loop.sessions.get_or_create(HEARTBEAT_SESSION)
        save_transcript(_workspace(config), start.started_at, list(session.messages))
        snap = meter.snapshot()
        payload = build_payload(
            start, messages=list(session.messages), cap=cap,
            experiments_now=experiments_digest(_workspace(config)),
            llm_now=(snap.calls, snap.input_tokens, snap.output_tokens))
        loop = asyncio.get_running_loop()
    except Exception as exc:
        logger.warning("cashmaxx: scorecard not built: {}", exc)
        return

    async def post() -> None:
        await meter.flush()  # this run's compute is booked before the guard sums the money
        try:
            async with guard_client(agent_config) as client:
                result = await client.record_run(payload)
            score: object = result.get("score")
            logger.info("cashmaxx: heartbeat scored {}", score)
        except Exception as exc:
            logger.warning("cashmaxx: scorecard not sent: {}", exc)

    task = loop.create_task(post())
    _scorecards.add(task)
    task.add_done_callback(_scorecards.discard)


_scorecards: set[asyncio.Task[None]] = set()


def start_compute_meter(agent_config: CashmaxxAgentConfig) -> None:
    """Count tokens of every model call; calls OpenRouter does not bill go to the guard."""
    from cashmaxx.plugin.compute_meter import meter

    async def send(payload: dict[str, Any]) -> object:
        async with guard_client(agent_config) as client:
            return await client.report_compute_usage(payload)

    meter.sender = send
    try:
        from nanobot.llm_usage import add_llm_call_listener

        add_llm_call_listener(meter.observe)
    except ImportError:  # older nanobot without the hook: no shadow pricing
        logger.warning("cashmaxx: nanobot has no LLM call listener; local compute is not priced")


def kick_workspace_refresh() -> None:
    """Run a pending workspace refresh in the background, if one is due and a loop is running.

    ``install`` runs before the gateway's event loop starts, so it only marks the refresh as
    pending; the first tool call, command or WebUI request then starts it.
    """
    if not state.refresh_pending:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    state.refresh_pending = False
    from cashmaxx.plugin.integrations import refresh_workspace

    task = loop.create_task(refresh_workspace())
    _background.add(task)
    task.add_done_callback(_background.discard)


_background: set[asyncio.Task[bool]] = set()


def install(
    agent_loop: AgentLoop,
    cron_service: CronService | None,
    config: Config,
    *,
    mcp_reload: Callable[[], Awaitable[dict[str, Any]]] | None = None,
) -> None:
    """Gateway hook: pin the config, register slash commands and enable the WebUI proxy routes.

    The money loop itself runs on nanobot's heartbeat (``<workspace>/HEARTBEAT.md``), so no extra
    cron job is registered here. ``cron_service`` is accepted for the documented signature.
    """
    del cron_service  # the heartbeat system job already drives the loop
    agent_config = getattr(config, "cashmaxx", None)
    if not isinstance(agent_config, CashmaxxAgentConfig):
        return
    from cashmaxx.plugin.commands import register_commands

    configure(agent_config, workspace=config.workspace_path)
    register_commands(agent_loop.commands)
    start_compute_meter(agent_config)
    state.mcp_reload = mcp_reload or _find_mcp_reload(agent_loop)
    state.installed = True
    state.refresh_pending = True
    kick_workspace_refresh()
    if not agent_config.agent_token:
        logger.warning("cashmaxx: no agent token configured; the guard will reject every call")
    if not config.gateway.heartbeat.enabled:
        logger.warning(
            "cashmaxx: gateway.heartbeat is disabled, so the money loop in HEARTBEAT.md never runs"
        )
    logger.info("cashmaxx: plugin installed (guard {})", agent_config.guard_url)
