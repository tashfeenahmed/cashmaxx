"""Count the tokens of model calls the guard cannot see, and report them for a shadow price.

OpenRouter spend is polled by the guard itself. Every other provider (a local model on the LAN,
a direct provider key) would otherwise look free in the P&L. nanobot passes each recorded call
to :meth:`ComputeMeter.observe` (``nanobot.llm_usage.add_llm_call_listener``); the meter adds up
tokens per model and :meth:`ComputeMeter.flush` sends them to the guard (``POST
/compute/usage``), which prices them with the owner's ``localCompute*UsdPerMtok`` settings.

The meter also keeps running totals of *all* calls, which the heartbeat scorecard uses.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

GUARD_BILLED_PROVIDERS = frozenset({"openrouter"})  # the guard polls these itself
FLUSH_EVERY_S = 60.0


@dataclass
class Tally:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

    def add(self, calls: int, tokens_in: int, tokens_out: int) -> None:
        self.calls += calls
        self.input_tokens += tokens_in
        self.output_tokens += tokens_out

    def to_json(self) -> dict[str, int]:
        return {"calls": self.calls, "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens}


Sender = Callable[[dict[str, Any]], Awaitable[object]]


@dataclass
class ComputeMeter:
    total: Tally = field(default_factory=Tally)
    pending: dict[str, Tally] = field(default_factory=lambda: {})
    retry: list[dict[str, Any]] = field(default_factory=lambda: [])  # failed batches, same ids
    last_flush: float = field(default_factory=time.monotonic)
    _lock: asyncio.Lock | None = None
    _tasks: set[asyncio.Task[None]] = field(default_factory=lambda: set[asyncio.Task[None]]())
    sender: Sender | None = None  # set by the plugin: posts one batch to the guard

    def observe(self, call: Any) -> None:
        """nanobot listener. Never raises; called from inside the provider."""
        usage = getattr(call, "usage", None)
        if usage is None or getattr(call, "error_kind", None):
            return
        tokens_in = int(getattr(usage, "input_tokens", 0) or 0)
        tokens_out = int(getattr(usage, "output_tokens", 0) or 0)
        self.total.add(1, tokens_in, tokens_out)
        provider = str(getattr(call, "provider", "") or "").lower()
        if provider in GUARD_BILLED_PROVIDERS:
            return
        model = f"{provider}/{getattr(call, 'model', '') or 'unknown'}"
        self.pending.setdefault(model, Tally()).add(1, tokens_in, tokens_out)
        if time.monotonic() - self.last_flush >= FLUSH_EVERY_S:
            self.schedule_flush()

    def snapshot(self) -> Tally:
        return Tally(self.total.calls, self.total.input_tokens, self.total.output_tokens)

    def schedule_flush(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.flush())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def flush(self) -> None:
        """Send pending tallies. A failed batch is resent later with the same id (no double count)."""
        if self.sender is None:
            return
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            self.last_flush = time.monotonic()
            batch, self.pending = self.pending, {}
            payloads, self.retry = list(self.retry), []
            for model, tally in batch.items():
                if tally.calls:
                    payloads.append({"batch_id": uuid.uuid4().hex, "model": model[:200],
                                     **tally.to_json()})
            for payload in payloads:
                try:
                    await self.sender(payload)
                except Exception as exc:
                    logger.warning("cashmaxx: compute usage report failed, will retry: {}", exc)
                    self.retry.append(payload)


meter = ComputeMeter()
