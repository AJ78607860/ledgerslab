"""Spend controls for paid model calls.

Every paid call must first reserve its worst-case cost (estimated input plus
``max_tokens`` of output at list price). Reservations are checked against a
total limit, per-provider daily limits and a per-task limit, and are settled
with the provider-reported usage afterwards. Unknown prices, unknown budgets,
an active stop or a missing explicit enablement all refuse the call.
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .store import Store

# USD per million tokens (input, output). Sources, checked 2026-12-09/10:
# OpenAI developers.openai.com/api/docs/pricing, Anthropic model pricing,
# OpenRouter model page (Priority tier used as a conservative ceiling).
DEFAULT_PRICES: dict[tuple[str, str], tuple[float, float]] = {
    ("openai", "gpt-6.2-sol"): (2.00, 10.00),
    ("openai", "gpt-5-nano"): (0.05, 0.40),
    ("anthropic", "claude-opus-5-5"): (4.00, 20.00),
    ("anthropic", "claude-sonnet-5-5"): (2.00, 10.00),
    ("anthropic", "claude-haiku-5-5"): (0.10, 0.50),
    ("openrouter", "google/gemini-3.6-flash"): (1.35, 6.75),
}

PAID_FLAG = "LEDGERSLAB_PAID_CALLS"


class BudgetRefused(Exception):
    """A paid call was refused by spend controls."""


@dataclass(frozen=True)
class BudgetPolicy:
    total_usd: float = 0.0
    per_provider_daily_usd: dict = field(default_factory=dict)
    per_task_usd: float = 0.0
    max_output_tokens: int = 1024

    @classmethod
    def from_env(cls, env=os.environ) -> "BudgetPolicy":
        """LEDGERSLAB_BUDGET='{"total_usd": 2, "per_provider_daily_usd":
        {"openai": 1}, "per_task_usd": 0.5, "max_output_tokens": 512}'.
        Absent or malformed configuration means a zero budget."""
        raw = env.get("LEDGERSLAB_BUDGET", "")
        if not raw:
            return cls()
        try:
            data = json.loads(raw)
            return cls(float(data.get("total_usd", 0)),
                       {k: float(v) for k, v in data.get("per_provider_daily_usd", {}).items()},
                       float(data.get("per_task_usd", 0)),
                       int(data.get("max_output_tokens", 1024)))
        except (ValueError, TypeError, AttributeError):
            return cls()


@dataclass(frozen=True)
class Reservation:
    id: int
    provider: str
    model: str
    reserved_usd: float


def estimate_tokens(text: str) -> int:
    # Conservative: about three characters per token, plus overhead.
    return math.ceil(len(text) / 3) + 32


def cost(prices: tuple[float, float], input_tokens: int, output_tokens: int) -> float:
    return (input_tokens * prices[0] + output_tokens * prices[1]) / 1_000_000


class Budget:
    def __init__(self, store: Store, policy: BudgetPolicy, prices=None,
                 enabled: bool | None = None, env=os.environ):
        self.store = store
        self.policy = policy
        self.prices = dict(DEFAULT_PRICES if prices is None else prices)
        self.enabled = (env.get(PAID_FLAG) == "enabled") if enabled is None else enabled
        self._env = env

    @property
    def env_stop(self) -> bool:
        return self._env.get("LEDGERSLAB_STOP", "").strip().lower() in ("1", "true", "yes", "on")

    def _day(self) -> str:
        return datetime.fromtimestamp(self.store.clock(), timezone.utc).strftime("%Y-%m-%d")

    def price(self, provider: str, model: str) -> tuple[float, float]:
        try:
            return self.prices[(provider, model)]
        except KeyError:
            raise BudgetRefused(f"no price configured for {provider}/{model}") from None

    def spent(self, provider: str | None = None, day: str | None = None,
              task: str | None = None) -> float:
        q = ("SELECT COALESCE(SUM(CASE WHEN status='settled' THEN actual_usd"
             " WHEN status='reserved' THEN reserved_usd ELSE 0 END),0) FROM spend WHERE 1=1")
        args: list = []
        for col, val in (("provider", provider), ("day", day), ("task", task)):
            if val is not None:
                q += f" AND {col}=?"
                args.append(val)
        with self.store._lock:
            return float(self.store.db.execute(q, args).fetchone()[0])

    def reserve(self, provider: str, model: str, prompt: str, max_output_tokens: int,
                task: str | None = None) -> Reservation:
        if not self.enabled:
            raise BudgetRefused(f"paid calls disabled (set {PAID_FLAG}=enabled)")
        if self.env_stop or self.store.stopped("provider:" + provider):
            raise BudgetRefused("stop switch active")
        if max_output_tokens > self.policy.max_output_tokens:
            raise BudgetRefused("max_output_tokens exceeds policy")
        worst = cost(self.price(provider, model), estimate_tokens(prompt), max_output_tokens)
        day = self._day()

        def fn(db):
            # Re-read totals inside the write transaction so concurrent
            # reservations cannot jointly overspend.
            def total(where, args):
                return float(db.execute(
                    "SELECT COALESCE(SUM(CASE WHEN status='settled' THEN actual_usd"
                    " WHEN status='reserved' THEN reserved_usd ELSE 0 END),0) FROM spend"
                    " WHERE " + where, args).fetchone()[0])
            if total("1=1", ()) + worst > self.policy.total_usd:
                raise BudgetRefused("total budget exhausted")
            limit = self.policy.per_provider_daily_usd.get(provider)
            if limit is None or total("provider=? AND day=?", (provider, day)) + worst > limit:
                raise BudgetRefused(f"daily budget for {provider} exhausted or unset")
            if task is not None and total("task=?", (task,)) + worst > self.policy.per_task_usd:
                raise BudgetRefused("per-task budget exhausted")
            cur = db.execute("INSERT INTO spend(ts,day,provider,model,task,reserved_usd,status)"
                             " VALUES (?,?,?,?,?,?,'reserved')",
                             (self.store.clock(), day, provider, model, task, worst))
            self.store._audit(db, task, provider, "reserve", model=model,
                              reserved_usd=round(worst, 6))
            return Reservation(cur.lastrowid, provider, model, worst)
        return self.store._tx(fn)

    def settle(self, res: Reservation, input_tokens: int | None,
               output_tokens: int | None) -> float:
        """Record actual cost. Missing usage is charged at the reservation."""
        if input_tokens is None or output_tokens is None:
            actual = res.reserved_usd
        else:
            actual = cost(self.price(res.provider, res.model), input_tokens, output_tokens)

        def fn(db):
            db.execute("UPDATE spend SET actual_usd=?, status='settled' WHERE id=?",
                       (actual, res.id))
            self.store._audit(db, None, res.provider, "settle", model=res.model,
                              actual_usd=round(actual, 6))
        self.store._tx(fn)
        return actual

    def release(self, res: Reservation) -> None:
        """The request was never sent (e.g. refused locally): free the hold."""
        self.store._tx(lambda db: db.execute(
            "UPDATE spend SET actual_usd=0, status='released' WHERE id=?", (res.id,)))
