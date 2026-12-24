"""Usage ledger and optional application-level spend limits.

The hard spending limits configured at each provider (OpenAI, Anthropic,
OpenRouter) are the source of truth for spend. This module always records
usage and estimated cost per call for reporting, and stops on a stop switch
or when paid calls have not been explicitly enabled for the run. Application
limits apply only if LEDGERSLAB_BUDGET is set; by default there are none.
"""
from __future__ import annotations

import json
import math
import os
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .store import Store
from .telemetry import WORKER_RUN_ID

# USD per million tokens (input, output), used only for cost estimates in
# usage reports. Sources, checked 2026-12-09/10: OpenAI pricing page,
# Anthropic model pricing, OpenRouter model page (Priority tier as ceiling).
# Unknown models are still allowed; their cost is reported as unpriced.
DEFAULT_PRICES: dict[tuple[str, str], tuple[float, float]] = {
    ("openai", "gpt-6.2-sol"): (2.00, 10.00),
    ("openai", "gpt-5-nano"): (0.05, 0.40),
    ("anthropic", "claude-opus-5-5"): (4.00, 20.00),
    ("anthropic", "claude-sonnet-5-5"): (2.00, 10.00),
    ("anthropic", "claude-haiku-5-5"): (0.10, 0.50),
    ("openrouter", "google/gemini-3.6-flash"): (1.35, 6.75),
}

# AJ's LLM Layer picks the model, and within one request may retry, fall back or
# escalate to a stronger tier, billing each attempt. The most it can bill for one
# request is six attempts: one retry per model (RETRY_KINDS, attempt 1 and 2) and
# escalation only to a stronger tier, of which there are three (fast, standard,
# smart). See AJ-LLM-Layer aj_llm_layer/gateway/router.py. The Layer's price here
# is therefore that whole bound: six attempts on its dearest catalogue model
# (Claude Opus 5.5 at $4/$20, checked 2026-11-25). Because it is the price itself,
# every check (task, pull request, day, week, total, administrator controls) and
# every stored reservation carries the full bound, so requests in flight together
# cannot pass a limit either (QA on #247, R5-F3). The cost the Layer reports is
# what gets recorded, and settling gives the unused part back.
LAYER_MAX_BILLED_ATTEMPTS = 6
LAYER_DEAREST_MODEL = (4.00, 20.00)
for _tier in ("fast", "standard", "smart"):
    DEFAULT_PRICES[("ajllm", _tier)] = tuple(LAYER_MAX_BILLED_ATTEMPTS * p for p in LAYER_DEAREST_MODEL)

PAID_FLAG = "LEDGERSLAB_PAID_CALLS"
WEEK_SECONDS = 7 * 24 * 3600


# Agent and function for calls made outside a recorded worker run (for
# example read-only reviews), so administrator controls still apply.
CALL_ATTRIBUTION: ContextVar[tuple[str | None, str | None] | None] = ContextVar(
    "call_attribution", default=None)

_FUNCTION = {"build": "build", "improve": "improve", "verify": "verify",
             "ready": "build", "review:1": "improve", "review:2": "verify"}


class BudgetRefused(Exception):
    """A paid call was refused (stop switch, not enabled or optional limit)."""


@dataclass(frozen=True)
class BudgetPolicy:
    """Optional application limits. ``None`` or a missing provider means no
    application limit; the provider's own hard limit still applies."""
    total_usd: float | None = None
    per_provider_daily_usd: dict = field(default_factory=dict)
    per_task_usd: float | None = None
    max_output_tokens: int | None = None
    weekly_usd: float | None = None
    # The fixed part of the weekly budget the agents' OpenRouter key may use. The
    # rest is Layer QA's. Stated, not read from the key, so adding, replacing or
    # enlarging a key never changes either share (QA on #247, R5-F1).
    agents_weekly_usd: float | None = None

    def __post_init__(self):
        for name in ("total_usd", "weekly_usd"):
            value = getattr(self, name)
            # No hard-coded amount: the administrator configures limits and
            # the provider key's own limit remains the outer bound.
            if value is not None and (isinstance(value, bool) or not (0 < value < float("inf"))):
                raise ValueError(f"{name} must be a positive, finite amount in USD")
        share = self.agents_weekly_usd
        if share is not None and (isinstance(share, bool) or not (0 <= share < float("inf"))):
            raise ValueError("agents_weekly_usd must be a finite amount in USD of 0 or more")
        if share is not None and self.weekly_usd is not None and share > self.weekly_usd:
            raise ValueError("agents_weekly_usd cannot be above weekly_usd")

    @property
    def key_cap(self) -> float | None:
        """The most the agents' OpenRouter key may be allowed: their stated share
        of the week when there is one, never above the weekly limit."""
        caps = [v for v in (self.weekly_cap, self.agents_weekly_usd) if v is not None]
        return min(caps) if caps and self.weekly_cap is not None else None

    @property
    def weekly_cap(self) -> float | None:
        """The weekly limit the runtime enforces (falls back to total_usd)."""
        caps = [v for v in (self.weekly_usd, self.total_usd) if v is not None]
        return min(caps) if caps else None

    @classmethod
    def from_env(cls, env=os.environ) -> "BudgetPolicy | None":
        """LEDGERSLAB_BUDGET='{"total_usd": 5, "per_provider_daily_usd":
        {"openai": 2}, "per_task_usd": 1, "max_output_tokens": 512}'.
        Unset means no application limits. Malformed configuration is an
        error rather than silently meaning "unlimited"."""
        raw = env.get("LEDGERSLAB_BUDGET", "").strip()
        if not raw:
            return None
        try:
            data = json.loads(raw)

            def num(k, conv=float):
                return None if data.get(k) is None else conv(data[k])
            return cls(num("total_usd"),
                       {k: float(v) for k, v in data.get("per_provider_daily_usd", {}).items()},
                       num("per_task_usd"), num("max_output_tokens", int), num("weekly_usd"),
                       num("agents_weekly_usd"))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("LEDGERSLAB_BUDGET is not valid JSON limits") from exc


@dataclass(frozen=True)
class Reservation:
    id: int
    provider: str
    model: str
    reserved_usd: float | None


def estimate_tokens(text: str) -> int:
    # Conservative: about three characters per token, plus overhead.
    return math.ceil(len(text) / 3) + 32


def cost(prices: tuple[float, float], input_tokens: int, output_tokens: int) -> float:
    return (input_tokens * prices[0] + output_tokens * prices[1]) / 1_000_000


# Carried spend (status 'carried', see Budget.carry) counts towards every
# limit, but is not a call: usage_report keeps it out of call and token totals.
_SUM = ("COALESCE(SUM(CASE WHEN status IN ('settled','carried') THEN COALESCE(actual_usd,0)"
        " WHEN status='reserved' THEN COALESCE(reserved_usd,0) ELSE 0 END),0)")


class Budget:
    def __init__(self, store: Store, policy: BudgetPolicy | None = None, prices=None,
                 enabled: bool | None = None, env=os.environ, control=None):
        self.store = store
        if control is None:
            from .control import gate_from_env
            control = gate_from_env(env)
        # Administrator controls (kill switches, model registry, budgets);
        # None only when no control source is configured or required.
        self.control = control
        if control is not None:
            # Attribute reservations to agent and function as they are made,
            # so in-flight spend counts towards agent and function budgets.
            store.db.execute("CREATE TABLE IF NOT EXISTS spend_attribution ("
                             "spend_id INTEGER PRIMARY KEY, agent TEXT, function TEXT)")
        self.policy = policy
        self.prices = dict(DEFAULT_PRICES if prices is None else prices)
        self.pricing_version = "2026-12-10" if prices is None else None
        self.enabled = (env.get(PAID_FLAG) == "enabled") if enabled is None else enabled
        self._env = env

    @property
    def env_stop(self) -> bool:
        return self._env.get("LEDGERSLAB_STOP", "").strip().lower() in ("1", "true", "yes", "on")

    def _day(self) -> str:
        return datetime.fromtimestamp(self.store.clock(), timezone.utc).strftime("%Y-%m-%d")

    def price(self, provider: str, model: str) -> tuple[float, float] | None:
        return self.prices.get((provider, model))

    def spent(self, provider: str | None = None, day: str | None = None,
              task: str | None = None, since: float | None = None) -> float:
        """Estimated spend from known prices (unpriced calls count as 0)."""
        q, args = f"SELECT {_SUM} FROM spend WHERE 1=1", []
        if since is not None:
            q += " AND ts>?"
            args.append(since)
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
        prices = self.price(provider, model)
        worst = (cost(prices, estimate_tokens(prompt), max_output_tokens)
                 if prices else None)
        policy, day = self.policy, self._day()
        if policy is not None:
            if policy.max_output_tokens is not None and max_output_tokens > policy.max_output_tokens:
                raise BudgetRefused("max_output_tokens exceeds policy")
            limited = (policy.total_usd is not None or policy.per_task_usd is not None
                       or policy.weekly_usd is not None
                       or provider in policy.per_provider_daily_usd)
            if limited and worst is None:
                raise BudgetRefused(f"no price for {provider}/{model}; cannot apply limits")

        def fn(db):
            def total(where, args):
                return float(db.execute(f"SELECT {_SUM} FROM spend WHERE " + where,
                                        args).fetchone()[0])
            if self.control is not None:
                # Same write transaction as the reservation: concurrent agents
                # cannot jointly exceed an administrator budget.
                agent, function = CALL_ATTRIBUTION.get() or (None, None)
                function = _FUNCTION.get(function, function)
                run_id = WORKER_RUN_ID.get()
                if run_id is not None:
                    row = db.execute("SELECT agent_id, function FROM worker_runs WHERE id=?",
                                     (run_id,)).fetchone()
                    if row is not None:
                        agent, function = row[0], _FUNCTION.get(row[1], row[1])
                self.control.check_request(db, provider, model, task, worst, agent, function,
                                           self.store.clock())
            if policy is not None and worst is not None:
                # Read inside the write transaction so concurrent reservations
                # cannot jointly exceed an optional limit.
                if policy.total_usd is not None and total("1=1", ()) + worst > policy.total_usd:
                    raise BudgetRefused("total budget exhausted")
                if (policy.weekly_usd is not None
                        and total("ts>?", (self.store.clock() - WEEK_SECONDS,)) + worst
                        > policy.weekly_usd):
                    raise BudgetRefused("weekly budget exhausted")
                limit = policy.per_provider_daily_usd.get(provider)
                if limit is not None and total("provider=? AND day=?",
                                               (provider, day)) + worst > limit:
                    raise BudgetRefused(f"daily budget for {provider} exhausted")
                if (task is not None and policy.per_task_usd is not None
                        and total("task=?", (task,)) + worst > policy.per_task_usd):
                    raise BudgetRefused("per-task budget exhausted")
            cur = db.execute("INSERT INTO spend(ts,day,provider,model,task,reserved_usd,status)"
                             " VALUES (?,?,?,?,?,?,'reserved')",
                             (self.store.clock(), day, provider, model, task, worst))
            if self.control is not None and (agent or function):
                db.execute("INSERT INTO spend_attribution VALUES (?,?,?)",
                           (cur.lastrowid, agent, function))
            self.store._audit(db, task, provider, "reserve", model=model,
                              reserved_usd=None if worst is None else round(worst, 6))
            return Reservation(cur.lastrowid, provider, model, worst)
        return self.store._tx(fn)

    def carry(self, usd: float, source: str) -> None:
        """Spend made outside this process that counts against this budget's
        total and weekly limits: a durable record read at the start of a run
        (QA's signed records on GitHub, a provider key's own weekly usage), so
        a fresh local ledger never means a fresh allowance (QA on #247, R3-F1).

        Stored as ``status='carried'``, apart from invocation records: it counts
        towards every limit, never as a call or as tokens, and usage_report
        shows it as carried spend (QA on #247, R4-F3)."""
        if not isinstance(usd, (int, float)) or isinstance(usd, bool) or not math.isfinite(usd) or usd < 0:
            raise ValueError("carried spend must be a finite amount of 0 or more")
        if usd == 0:
            return
        clock, day = self.store.clock(), self._day()
        self.store._tx(lambda db: db.execute(
            "INSERT INTO spend(ts,day,provider,model,task,reserved_usd,actual_usd,status)"
            " VALUES (?,?,?,?,?,?,?,'carried')", (clock, day, "carried", source[:80], None, usd, usd)))

    def settle(self, res: Reservation, input_tokens: int | None,
               output_tokens: int | None, *, response_model: str | None = None,
               duration: float | None = None, status: str = "success",
               usage: dict | None = None, actual_usd: float | None = None) -> float | None:
        """Record usage and estimated cost. A cost the service itself reported
        (``actual_usd``) wins; otherwise missing usage is charged at the
        reservation estimate (or left unpriced)."""
        prices = self.price(res.provider, res.model)
        if actual_usd is not None:
            # The service's own figure: a success, or a reply that was billed and
            # then refused by the caller (providers.AJLayerProvider).
            actual = float(actual_usd)
            if res.provider == "ajllm" and res.reserved_usd is not None and actual > res.reserved_usd + 1e-9:
                # Above the bound the limits were checked against: the
                # charge is recorded, and this provider takes no further call
                # until a person looks (fail closed, QA on #247, R5-F3).
                self.store.stop("provider:" + res.provider, "charge above the verified per-request bound")
        elif input_tokens is None or output_tokens is None:
            actual = res.reserved_usd
        elif prices is None:
            actual = None
        else:
            actual = cost(prices, input_tokens, output_tokens)

        usage = usage or {}
        billed = usage.get("cost")
        if (res.provider == "openrouter" and isinstance(billed, (int, float))
                and not isinstance(billed, bool) and 0 < billed < 1e6):
            # A reported 0 is not trusted: it would let the spend limits
            # undercount. The local estimate stands instead.
            # What OpenRouter actually charged, cache discounts included. The
            # local price table charges every input token at full price.
            actual = float(billed)
        cached = usage.get("prompt_tokens_details", {})
        reasoning = usage.get("completion_tokens_details", {})
        cached = cached.get("cached_tokens") if isinstance(cached, dict) else None
        reasoning = reasoning.get("reasoning_tokens") if isinstance(reasoning, dict) else None
        cached = usage.get("cache_read_input_tokens", cached)

        def fn(db):
            db.execute("UPDATE spend SET actual_usd=?, input_tokens=?, output_tokens=?,"
                       " status='settled' WHERE id=?",
                       (actual, input_tokens, output_tokens, res.id))
            db.execute("INSERT OR REPLACE INTO invocations VALUES (?,?,?,?,?,?,?,?,?)",
                       (res.id, WORKER_RUN_ID.get(), response_model, duration, status,
                        cached, reasoning, json.dumps(usage), self.pricing_version))
            self.store._audit(db, None, res.provider, "settle", model=res.model,
                              input_tokens=input_tokens, output_tokens=output_tokens,
                              actual_usd=None if actual is None else round(actual, 6))
        self.store._tx(fn)
        return actual

    def release(self, res: Reservation) -> None:
        """The request was never sent: free the hold."""
        self.store._tx(lambda db: db.execute(
            "UPDATE spend SET actual_usd=0, status='released' WHERE id=?", (res.id,)))

    def usage_report(self) -> dict:
        """Calls, tokens and estimated cost per provider/model, plus totals."""
        with self.store._lock:
            rows = self.store.db.execute(
                "SELECT provider, model, COUNT(*) AS calls,"
                " COALESCE(SUM(input_tokens),0) AS tin, COALESCE(SUM(output_tokens),0) AS tout,"
                " SUM(CASE WHEN actual_usd IS NULL THEN 1 ELSE 0 END) AS unpriced,"
                " COALESCE(SUM(actual_usd),0) AS usd, MIN(day) AS first, MAX(day) AS last"
                " FROM spend WHERE status='settled' GROUP BY provider, model"
                " ORDER BY provider, model").fetchall()
            carried = self.store.db.execute(
                "SELECT model AS source, COALESCE(SUM(actual_usd),0) AS usd FROM spend"
                " WHERE status='carried' GROUP BY model ORDER BY model").fetchall()
        models = [{"provider": r["provider"], "model": r["model"], "calls": r["calls"],
                   "input_tokens": r["tin"], "output_tokens": r["tout"],
                   "unpriced_calls": r["unpriced"], "estimated_usd": round(r["usd"], 6),
                   "first_day": r["first"], "last_day": r["last"]} for r in rows]
        return {"source_of_truth": "provider hard spending limits",
                "application_limits": None if self.policy is None else {
                    "total_usd": self.policy.total_usd,
                    "weekly_usd": self.policy.weekly_usd,
                    "per_provider_daily_usd": self.policy.per_provider_daily_usd,
                    "per_task_usd": self.policy.per_task_usd},
                "models": models,
                "total_calls": sum(m["calls"] for m in models),
                "total_estimated_usd": round(sum(m["estimated_usd"] for m in models), 6),
                # Spend made elsewhere and counted towards the limits, not calls
                # made here (QA on #247, R4-F3).
                "carried": [{"source": r["source"], "usd": round(r["usd"], 6)} for r in carried],
                "carried_usd": round(sum(r["usd"] for r in carried), 6)}
