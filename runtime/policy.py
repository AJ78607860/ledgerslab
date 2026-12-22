"""Execution policy: every limit that governs cost and reliability, in one place.

Ledger's Lab's agents used to carry these as scattered constants, so a model
that kept failing, a stage that ate the whole budget or a reasoning model that
spent its reply on hidden thinking each needed a separate patch. This module is
the one place they are decided, documented and tested (see
docs/agent-economics.md). It holds no state and changes no settings.

Every rule here was set from evidence: the 19 December 2026 runs of #128–#130
cost $13.72, about 30% of it on one model's empty replies retried three times.
"""
from __future__ import annotations

import os

READY, REVIEW1, REDTEAM, REVIEW2 = "ready", "review:1", "redteam", "review:2"
STAGE_ORDER = (READY, REVIEW1, REDTEAM, REVIEW2)

# -- a model that is not working ---------------------------------------------
# Unreadable replies (empty, cut off, malformed) in one agent run. Every one is
# billed. Past these totals the run stops: the model is not doing this task.
MAX_EMPTY_IN_A_ROW = 4
MAX_EMPTY_REPLIES = 6
MAX_UNREADABLE_REPLIES = 10
# Replies that are prose with no JSON at all, in a row. A model that answers
# in prose three times running is not following the reply format, and every
# such reply is billed: stop and hand the task to another vendor sooner.
MAX_PROSE_IN_A_ROW = 3
SILENT_FAILURE = "the model kept sending empty replies"
UNREADABLE_FAILURE = "the model kept sending unreadable replies"
BROKEN_MODEL = (SILENT_FAILURE, UNREADABLE_FAILURE)

# How many build attempts a model gets once it has stopped for one of those
# reasons: the build then fails over to another vendor at once, instead of
# retrying the same model three times.
BUILD_BROKEN_ATTEMPTS = 1
# The same for a review, the red team or the final check (#193, from #182: one
# vendor sent nothing usable to six paid attempts at one head, $1.43, and no
# red-team verdict). After one such signed failure the vendor is not paid again
# for the same head in that round, at that stage or any later one: the stage is
# handed on once to a vendor still independent of the change (MAX_REASSIGNS), or
# the task pauses, before any spend, saying why. A new head clears it. One
# unreadable reply is never enough: only a run that stopped for one of the
# reasons above counts.
STAGE_BROKEN_ATTEMPTS = 1


def broken_model(reason: str | None) -> bool:
    """A signed failure reason that says the model, not the task, failed."""
    return bool(reason) and str(reason).startswith(BROKEN_MODEL)


# -- budget shares -------------------------------------------------------------
# Of a task's budget, the share each later stage keeps back while an earlier
# stage runs, so a costly build cannot starve the reviews, the red team and the
# verifier. Unused money rolls forward: a stage may spend whatever earlier
# stages left, less what the stages after it keep.
STAGE_RESERVE = {READY: 0.0, REVIEW1: 0.10, REDTEAM: 0.10, REVIEW2: 0.10}


def later_reserve(stage: str, task_usd: float) -> float:
    """USD kept back for the stages after ``stage``."""
    if stage not in STAGE_ORDER or not task_usd or task_usd <= 0:
        return 0.0
    later = STAGE_ORDER[STAGE_ORDER.index(stage) + 1:]
    return round(task_usd * sum(STAGE_RESERVE[s] for s in later), 4)


# -- reasoning models ----------------------------------------------------------
# A reasoning model can spend its whole output allowance on hidden thinking and
# return an empty reply, which is still billed. For vendors listed here
# (LEDGERSLAB_REASONING_CAP_VENDORS, comma-separated; "none" to switch off),
# hidden reasoning is capped at this share of the reply's token allowance.
REASONING_SHARE = 0.5
# Kimi, DeepSeek and Qwen thinking models can do the same (QA #178).
DEFAULT_REASONING_CAP_VENDORS = frozenset({"google", "moonshotai", "deepseek", "qwen"})


def reasoning_cap(vendor: str, max_tokens: int, env=os.environ) -> int | None:
    raw = env.get("LEDGERSLAB_REASONING_CAP_VENDORS")
    if raw is None:
        vendors = DEFAULT_REASONING_CAP_VENDORS
    else:
        vendors = frozenset(v.strip() for v in raw.split(",") if v.strip() and v.strip() != "none")
    if vendor not in vendors or max_tokens < 2:
        return None
    return max(1, int(max_tokens * REASONING_SHARE))


# -- prompt caching ------------------------------------------------------------
# Providers that cache only what a request marks (Anthropic) get explicit
# breakpoints on the system prompt and the newest turn; the others cache stable
# prefixes on their own. Either way the runtime keeps earlier turns unchanged
# where it can, so the cache hits.
EXPLICIT_CACHE_VENDORS = frozenset({"anthropic"})


def explicit_cache(vendor: str) -> bool:
    return vendor in EXPLICIT_CACHE_VENDORS
