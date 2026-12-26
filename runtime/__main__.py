"""Command line: python -m runtime <command>

  simulate          local simulation with fake workers (free)
  verify-caliber    GitHub App read-only verification (free; needs secrets)
  smoke             one bounded call per provider (paid; manual runs only)
  pilot             read-only Caliber pilot: metrics (free), --review N (paid)
  serve             webhook endpoint feeding the dispatcher (no paid peers)
  usage             usage and estimated cost from the local ledger
  provider-limits   check provider hard spending limits where readable
  run               autonomous execution: --discover (free) or --issue N (paid)
  stop / resume     set or clear a stop switch in the state database
  tenants           multi-tenant GitHub App: sync, list or disconnect customers
  mission           onboard an authorised repository and plan a mission (read-only)

Output is JSON containing booleans, counts and costs only.
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
from pathlib import Path
import logging
import math
import os
import re
import sys
import time
from urllib.parse import quote

from .budget import Budget, BudgetPolicy, BudgetRefused
from .github_app import AppAuthError, GitHubApp, verify_readonly
from .providers import ProviderError, Redactor, make_provider, provider_limit_status
from .store import Store

SECRET_ENVS = ("LEDGERSLAB_ENVIRONMENT_READ_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY",
               "CALIBER_APP_PRIVATE_KEY", "CALIBER_APP_ID", "CALIBER_INSTALLATION_ID",
               "CALIBER_REPOSITORY", "LEDGERSLAB_WEBHOOK_SECRET", "LEDGERSLAB_TOWER_TOKEN",
               "LEDGERSLAB_APP_PRIVATE_KEY", "ARENA_APP_PRIVATE_KEY",
               "LEDGERSLAB_REPOSITORY", "ARENA_REPOSITORY", "LEDGERSLAB_PILOT_APP_PRIVATE_KEY",
               "LEDGERSLAB_PILOT_OPENROUTER_KEY", "LEDGERSLAB_PILOT_HANDOVER_KEY",
               "LEDGERSLAB_CONTROL_KEY", "LEDGERSLAB_CONTROL_PUBLISH_TOKEN",
               "LEDGERSLAB_ADMIN_TOKEN", "LEDGERSLAB_ADMIN_TOKEN_SHA256", "LEDGERSLAB_TOWER_INGEST_SECRET",
               "JARVIS_OPENROUTER_KEY", "AJ_LLM_LAYER_KEY", "LEDGERSLAB_SESSION_SECRET",
               "LEDGERSLAB_QA_APP_PRIVATE_KEY")


def _setup_logging():
    handler = logging.StreamHandler(sys.stderr)
    handler.addFilter(Redactor([os.environ.get(k, "") for k in SECRET_ENVS]))
    logging.basicConfig(level=logging.INFO, handlers=[handler])


def _emit(data: dict) -> None:
    text = json.dumps(data, indent=2, sort_keys=True)
    print(Redactor([os.environ.get(k, "") for k in SECRET_ENVS]).mask(text), flush=True)


def _env_stop() -> bool:
    return os.environ.get("LEDGERSLAB_STOP", "").strip().lower() in ("1", "true", "yes", "on")


def _store(args) -> Store:
    return Store(args.state)


def _app_client():
    app = GitHubApp(os.environ.get("CALIBER_APP_ID", ""),
                    os.environ.get("CALIBER_APP_PRIVATE_KEY", ""))
    return verify_readonly(app, os.environ.get("CALIBER_INSTALLATION_ID") or None,
                           os.environ.get("CALIBER_REPOSITORY") or None)


def cmd_simulate(args) -> int:
    from .sim import simulate
    _emit(asyncio.run(simulate(tasks=args.tasks, peers=args.peers)))
    return 0


def cmd_verify(args) -> int:
    try:
        report, _ = _app_client()
    except AppAuthError as exc:
        _emit({"read_only_verified": False, "error": str(exc)})
        return 2
    _emit(report.as_dict())
    return 0 if report.read_only_verified else 2


def _limit_guard(providers) -> tuple[dict, list[str]]:
    """Provider hard limits are the source of truth. Where a provider lets us
    read its limit (OpenRouter) and none is set, its calls are refused."""
    limits = provider_limit_status(providers)
    refused = [n for n, v in limits.items() if v.get("verified_via_api")
               and v.get("hard_limit_set") is False]
    for p in providers:
        if p.name in refused:
            p.budget.store.stop("provider:" + p.name, "no provider hard limit", actor="limits")
    return limits, refused


def _refuse_caliber_paid() -> int | None:
    from .activation import assert_caliber_activation, verify_hosted_caliber_environment
    try:
        assert_caliber_activation(os.environ)
        verify_hosted_caliber_environment(os.environ)
    except AppAuthError as exc:
        _emit({"error": str(exc)})
        return 2
    return None


def cmd_smoke(args) -> int:
    if _env_stop():
        _emit({"stopped": True})
        return 3
    if (refused := _refuse_caliber_paid()) is not None:
        return refused
    store = _store(args)
    budget = Budget(store, BudgetPolicy.from_env())
    providers = [make_provider(n, budget) for n in args.providers.split(",")]
    limits, _ = _limit_guard(providers)
    results = {}
    for p in providers:
        try:
            c = p.complete("You are a connectivity check.", "Reply with exactly: OK",
                           max_tokens=args.max_tokens, task="smoke")
            results[p.name] = {"ok": True, "model": c.model, "vendor": c.vendor,
                               "replied_ok": "ok" in c.text.lower(),
                               "input_tokens": c.input_tokens,
                               "output_tokens": c.output_tokens,
                               "estimated_usd": None if c.cost_usd is None
                               else round(c.cost_usd, 6)}
        except (BudgetRefused, ProviderError) as exc:
            results[p.name] = {"ok": False, "model": p.model, "error": str(exc)}
    _emit({"results": results, "provider_limits": limits, "usage": budget.usage_report()})
    return 0 if all(v["ok"] for v in results.values()) else 2


def cmd_usage(args) -> int:
    _emit(Budget(_store(args), BudgetPolicy.from_env(), enabled=False).usage_report())
    return 0


def cmd_limits(args) -> int:
    budget = Budget(_store(args), None, enabled=False)
    _emit(provider_limit_status([make_provider(n, budget) for n in
                                 ("openai", "anthropic", "openrouter")]))
    return 0


def cmd_pilot(args) -> int:
    from .pilot import backlog_metrics, review_pilot
    if _env_stop():
        _emit({"stopped": True})
        return 3
    if args.review and (refused := _refuse_caliber_paid()) is not None:
        return refused
    report, client = _app_client()
    if not report.read_only_verified or client is None:
        _emit({"read_only_verified": False, "error": report.error})
        return 2
    repo = os.environ.get("CALIBER_REPOSITORY") or client.repositories()[0]["full_name"]
    out = {"read_only_verified": True, "metrics": backlog_metrics(client, repo)}
    if args.review:
        store = _store(args)
        budget = Budget(store, BudgetPolicy.from_env())
        providers = [make_provider(n, budget) for n in ("openai", "anthropic", "openrouter")]
        out["provider_limits"], _ = _limit_guard(providers)
        if len({p.vendor for p in providers}) < 3:
            _emit({"error": "three distinct underlying vendors required"})
            return 2
        out["review"] = review_pilot(client, repo, providers, budget, store,
                                     max_prs=args.review)
        out["usage"] = budget.usage_report()
    _emit(out)
    return 0


def cmd_serve(args) -> int:
    from .dispatcher import Dispatcher
    from .server import WebhookServer
    from .sim import team
    secret = os.environ.get("LEDGERSLAB_WEBHOOK_SECRET", "").encode()
    if not secret:
        _emit({"error": "LEDGERSLAB_WEBHOOK_SECRET not configured"})
        return 2
    store = _store(args)
    tenants = stores = None
    if args.multi_tenant:
        from .tenancy import TenantStores, registry_from_env
        if args.peers != "none":
            _emit({"error": "--multi-tenant queues events per tenant; use --peers none"})
            return 2
        tenants, stores = registry_from_env(), TenantStores(_tenant_root())
    disp = Dispatcher(store, team(args.peers_count)) if args.peers == "simulated" else None
    server = WebhookServer(store, disp, secret, args.host, args.port, tenants=tenants,
                           store_for=stores.get if stores else None)
    logging.getLogger("ledgerslab").info("listening on %s:%s (peers=%s)", args.host,
                                         server.port, args.peers)
    try:
        asyncio.run(server.run())
    except KeyboardInterrupt:
        pass
    return 0


def cmd_recon(args) -> int:
    from .recon import recon
    report, client = _app_client()
    if not report.read_only_verified or client is None:
        _emit({"read_only_verified": False, "error": report.error})
        return 2
    repo = os.environ.get("CALIBER_REPOSITORY") or client.repositories()[0]["full_name"]
    _emit(recon(client, repo))
    return 0


def cmd_agent(args) -> int:
    """Advance the one task labelled agent-task as far as the gates allow."""
    from .caliber import advance
    from .github_app import select_installation, write_client
    if _env_stop():
        _emit({"stopped": True})
        return 3
    if (refused := _refuse_caliber_paid()) is not None:
        return refused
    report, reader = _app_client()
    if not report.read_only_verified or reader is None:
        _emit({"read_only_verified": False, "error": report.error})
        return 2
    app = GitHubApp(os.environ["CALIBER_APP_ID"], os.environ["CALIBER_APP_PRIVATE_KEY"])
    repo = os.environ.get("CALIBER_REPOSITORY") or reader.repositories()[0]["full_name"]
    out: dict = {"read_only_verified": True}
    try:
        inst = select_installation(app, os.environ.get("CALIBER_INSTALLATION_ID") or None)
        gh = write_client(app, inst, repo)
    except AppAuthError as exc:
        _emit({**out, "write_access": False, "error": str(exc)})
        return 2
    out["write_access"] = True
    redactor = Redactor(gh.secret_values())
    logging.getLogger().handlers[0].addFilter(redactor)
    login = app.app()["slug"] + "[bot]"
    store = Store(args.state, lease_ttl=3600)
    budget = Budget(store, BudgetPolicy.from_env())
    providers = [make_provider(n, budget) for n in ("openai", "anthropic", "openrouter")]
    for p in providers:
        if p.name == "anthropic":
            p.effort = "medium"
    out["provider_limits"], _ = _limit_guard(providers)
    if args.slots is not None and args.slots != 1:
        # Spend reservations live in this job's own ledger.db, so parallel
        # jobs could each reserve against the whole cap. Serial until the
        # ledger is shared.
        _emit({**out, "error": "parallel slots are disabled: the spend ledger is per job"})
        return 2
    if args.slots is None and args.issue is None:
        # Original single-task mode: exactly one open agent-task issue.
        try:
            out.update(advance(gh, providers, store, login, f"https://github.com/{repo}.git",
                               max_steps=args.max_steps, ci_timeout=args.ci_timeout))
        except AppAuthError as exc:
            out["error"] = str(exc)
            _emit({**out, "usage": budget.usage_report()})
            return 2
        out["usage"] = budget.usage_report()
        _emit(out)
        return 0 if out.get("stage_at_end") not in (None,) else 2
    # Queue mode: every eligible agent-task issue, worked one after another
    # in this job (one spend ledger), following the repository's own review conventions. Logs hold
    # counts and stages only.
    from .autonomous import settings
    from .caliber import CALIBER_BASE_BRANCH, Conventions, discover_tasks
    try:
        template = gh.get_text(f"{gh.base}/contents/.github/pull_request_template.md"
                               f"?ref={quote(CALIBER_BASE_BRANCH, safe='')}",
                               "application/vnd.github.raw+json")
    except AppAuthError:
        template = None
    # AJ, 11 Dec 2026: Ledger's Lab work for Caliber waits for AJ's own
    # approval; `needs-aj` stops Caliber's merger until AJ clears it.
    conv = Conventions(template=template, human_gate=("needs-aj",))
    if args.issue is not None:
        mine = [args.issue]
        out["queue"] = {"tasks": 1}
    else:
        trusted = set(settings()["trusted_ids"])
        q = discover_tasks(gh, trusted, conv)
        if q["stopped"]:
            _emit({**out, "stopped": True})
            return 3
        mine = q["tasks"][args.slot::args.slots]
        out["queue"] = {"eligible": len(q["tasks"]), "waiting_or_skipped": len(q["skipped"]),
                        "this_slot": len(mine)}
    deadline, results = time.monotonic() + args.time_budget, []
    for number in mine:
        if time.monotonic() > deadline:
            results.append({"deferred": True})
            continue
        try:
            r = advance(gh, providers, store, login, f"https://github.com/{repo}.git",
                        max_steps=args.max_steps, ci_timeout=args.ci_timeout,
                        issue=number, conventions=conv)
            results.append({k: r.get(k) for k in ("stage_at_start", "stage_at_end", "pr_opened",
                                                    "ci", "handed_off", "held", "stopped")})
        except AppAuthError as exc:
            results.append({"error": str(exc)[:120]})
    out["results"], out["usage"] = results, budget.usage_report()
    _emit(out)
    return 2 if any("error" in r for r in results) else 0


def is_ledgerslab(repository: str) -> bool:
    """The paid pilot runs only on Ledger's Lab. The repository moved to
    LedgersLabAI on 24 Dec 2026 and the old name redirects: both are Ledger's
    Lab, nothing else is."""
    from .qa_repos import LEDGERSLAB_REPOS
    return (repository or "").strip().lower() in LEDGERSLAB_REPOS


def cmd_dispatch(args) -> int:
    """One Ledger's Lab task. Manual: an approved issue and digest. Autonomous
    (``run --issue``): the issue's own digest, pinned for the whole pass."""
    import fcntl
    import re

    from .caliber import issue_queue_blocked, open_flag
    from .github_app import select_installation, write_client
    from .handover import approved_issue, task_digest
    from .live_pilot import STAGING, advance_pilot, ensure_staging
    from .pilot_gates import verify_github_gates, verify_pilot_installation, verify_workflow_context
    from .budget import WEEK_SECONDS
    from .pilot_spend import pilot_providers, weekly_aggregate
    from .projects import dispatch_project

    if _env_stop():
        _emit({"stopped": True})
        return 3
    autonomous = getattr(args, "autonomous", False)
    if not args.preflight and (os.environ.get("LEDGERSLAB_PAID_CALLS") != "enabled"
                               or (not autonomous
                                   and os.environ.get("LEDGERSLAB_DISPATCH_ENABLED") != "true")):
        _emit({"error": "paid pilot disabled"})
        return 2
    store = lock = None
    try:
        if args.issue <= 0 or not (autonomous or re.fullmatch(r"[a-f0-9]{64}", args.approved_digest)):
            raise ValueError("the pilot requires an issue number and approved SHA-256 task digest")
        if args.issue == 8:
            raise ValueError("issue #8 is excluded from paid dispatch")
        if not 1 <= args.max_steps <= 40 or not 1 <= args.ci_timeout <= 1200:
            raise ValueError("pilot step or CI wait limit out of range")
        project = dispatch_project("ledgerslab")
        if not is_ledgerslab(project.repository):
            raise ValueError("the paid pilot is restricted to Ledger’s Lab")
        # The durable worker (docs/worker.md) is the one other executor: it
        # proves the same thing, that only main's current head spends money,
        # once it can read main (below, before any paid call).
        on_worker = autonomous and os.environ.get("LEDGERSLAB_EXECUTOR") == "worker"
        if on_worker:
            # The worker stops a task with SIGTERM to its process group. Exit
            # through the normal path so cleanup runs (the isolated test
            # container is removed in a finally block).
            import signal

            def _stop(*_):
                raise SystemExit(143)
            signal.signal(signal.SIGTERM, _stop)
        if not args.preflight and not on_worker:
            verify_workflow_context(os.environ, project.repository, autonomous)
        policy = BudgetPolicy.from_env()
        if not policy or not policy.weekly_cap or not math.isfinite(policy.weekly_cap):
            raise ValueError("project dispatch requires a positive weekly_usd budget")
        raw_authors = os.environ.get("LEDGERSLAB_PILOT_TRUSTED_AUTHOR_IDS", "")
        if not re.fullmatch(r"[1-9][0-9]*(?:,[1-9][0-9]*)*", raw_authors):
            raise ValueError("configure explicit trusted issue author IDs for the paid pilot")
        authors = {int(value) for value in raw_authors.split(",")}
        secret = os.environ.get("LEDGERSLAB_PILOT_HANDOVER_KEY", "").encode()
        if len(secret) < 32:
            raise ValueError("configure a dedicated pilot handover signing secret")
        app = GitHubApp(os.environ.get("LEDGERSLAB_PILOT_APP_ID", ""),
                        os.environ.get("LEDGERSLAB_PILOT_APP_PRIVATE_KEY", ""))
        installation_id = os.environ.get("LEDGERSLAB_PILOT_INSTALLATION_ID")
        if not installation_id:
            raise ValueError("configure the dedicated pilot App installation")
        installation = select_installation(app, installation_id)
        verify_pilot_installation(app, installation, project.repository)
        gh = write_client(app, installation, project.repository)
        logging.getLogger().handlers[0].addFilter(Redactor(gh.secret_values()))
        login = app.app()["slug"] + "[bot]"
        if on_worker and not args.preflight:
            from .worker import WorkerRefused, verify_worker_context
            try:
                verify_worker_context(os.environ, gh, project.test_image,
                                      check_executor=False)   # the worker checked it
            except WorkerRefused as exc:
                raise AppAuthError(str(exc)) from None
        # Production (main) must keep its human merge gate in every mode.
        verify_github_gates(gh, project, per_run_approval=not autonomous)
        if autonomous:
            # Verified work merges into staging without a human; main does not.
            gh.merge_base = STAGING
            ensure_staging(gh, project.base_branch)
            project = dataclasses.replace(project, base_branch=STAGING)
            from .autonomous import finalise, why_ineligible
            if _env_stop() or open_flag(gh, "team:stop"):
                # A stop means no writes at all, not even bookkeeping.
                _emit({"stopped": True})
                return 0
            current = gh.get(f"{gh.base}/issues/{args.issue}")
            merged = finalise(gh, current, authors)
            if merged:
                # Someone merged the agent PR: the task is done, whatever its labels.
                _emit({"finalised": args.issue, "merged_pr": merged})
                return 0
            from .live_pilot import resume_if_recoverable
            if resume_if_recoverable(gh, current, task_digest(gh.repo, current), login, secret):
                current = gh.get(f"{gh.base}/issues/{args.issue}")
            reason = why_ineligible(current, authors)
            if reason:
                # Completed, held or relabelled since discovery: nothing to do.
                _emit({"skipped": reason})
                return 0
            args.approved_digest = task_digest(gh.repo, current)
        if args.preflight:
            issue = approved_issue(gh, args.issue, args.approved_digest, authors)
            if issue_queue_blocked(issue):
                raise AppAuthError(
                    "pilot issue must be labelled agent-task and ready and must not be held")
            if open_flag(gh, "team:stop"):
                raise AppAuthError("pilot task stopped, held or lease expired")
            store = Store()
            checked = pilot_providers(os.environ, Budget(store, policy, prices={}, enabled=False),
                                      workforce=autonomous and project.base_branch == STAGING)
            weekly_remaining_usd = round(checked[0].verify_cap(), 4)
            _emit({"verified_repository_gates": True, "verified_pilot_installation": True,
                   "verified_billing_cap": True,
                   "weekly_cap_usd": policy.weekly_cap,
                   "weekly_remaining_usd": weekly_remaining_usd,
                   "approved_task": True, "model_calls": 0})
            return 0
        if args.state == ":memory:":
            raise ValueError("paid pilot requires a filesystem ledger lock")
        lock = open(os.path.realpath(args.state) + ".dispatch.lock", "a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("another dispatch pass owns this ledger") from None
        store = Store(args.state, lease_ttl=3600)
        budget = Budget(store, policy, prices={})
        loaded, billing = [], {}

        def weekly_usage():
            return round(float(weekly_aggregate(loaded[0].metadata("/api/v1/key"))), 6)

        def load_providers(*, workforce):
            if budget.spent(since=store.clock() - WEEK_SECONDS) >= policy.weekly_cap:
                raise ValueError("weekly budget exhausted")
            loaded[:] = pilot_providers(os.environ, budget, workforce=workforce)
            billing["provider_weekly_usage_before_usd"] = weekly_usage()
            return loaded

        def reserve(usd):
            """Budget first: recruit only while ``usd`` is still spendable this
            week, by the runtime's ledger and by the provider key's own limit."""
            if not loaded or budget.spent(since=store.clock() - WEEK_SECONDS) + usd > policy.weekly_cap:
                return False
            try:
                return loaded[0].verify_cap() >= usd
            except ProviderError:
                return False

        def router(vendors, number):
            """Measured routing (docs/agent-economics.md): the recent tasks'
            signed records choose the first builder and bench failing models."""
            from .economics import read_records
            from .router import WINDOW, recommend
            found = gh.get(f"{gh.base}/issues?state=all&labels=agent-task&sort=updated"
                           f"&direction=desc&per_page={WINDOW}")
            recent = [i["number"] for i in found if "pull_request" not in i]
            return recommend(lambda n: read_records(gh, n, login, secret), recent, vendors, number)

        try:
            if autonomous:
                report = _advance_autonomously(
                    gh, lambda: advance_pilot(gh, load_providers, store, login, project, args.issue,
                                              args.approved_digest, authors, secret, args.max_steps,
                                              args.ci_timeout, autonomous=True,
                                              reserve=reserve, router=router), args.issue)
            else:
                report = advance_pilot(gh, load_providers, store, login, project, args.issue,
                                       args.approved_digest, authors, secret, args.max_steps,
                                       args.ci_timeout)
        finally:
            if loaded:
                try:
                    billing["provider_weekly_usage_after_usd"] = weekly_usage()
                except (KeyError, TypeError, ValueError, ProviderError):
                    billing["provider_weekly_usage_after_usd"] = None
        # Provider-reported charges (aggregate for the key, so concurrent use of
        # the same key elsewhere is included) next to the runtime's own estimate.
        report["billing"] = {**billing, "weekly_cap_usd": policy.weekly_cap,
                             "runtime_estimated_usd": round(
                                 budget.spent(since=store.clock() - WEEK_SECONDS), 6)}
        _emit(report)
        return 2 if report.get("stage_failed") or report.get("error") else 0
    except (AppAuthError, ValueError, ProviderError) as exc:
        _emit({"error": str(exc)})
        return 2
    except OSError as exc:
        _emit({"error": type(exc).__name__})
        return 2
    finally:
        if store:
            store.db.close()
        if lock:
            lock.close()


def pause_class(report: dict) -> str:
    """A fixed code for why a task stopped, for people and the Control Tower."""
    error = str(report.get("error") or "")
    if "inconclusive" in error:
        return "redteam-inconclusive"
    if error.startswith("impossible as written"):
        return "impossible"
    if error.startswith("scout:"):
        return "scout"
    if error.startswith("no builder could finish"):
        return "builders-exhausted"
    if error.startswith("no vendor could finish"):
        return "stage-stalled"
    if "retry limit" in error:
        return "reviews-exhausted"
    if "PR" in error or "branch" in error:
        return "pr-mismatch"
    if "budget" in error:
        return "budget"
    return "runtime-error"


def pause_advice(report: dict) -> str:
    kind = pause_class(report)
    if kind == "redteam-inconclusive":
        return ("The red team's tests were flaky or could not run, so nothing was counted as "
                "passed or resolved and removing `needs-human` alone will not restart it. A "
                "maintainer can read the red-team evidence on the PR, then close the PR to "
                "start afresh, or narrow the issue.")
    if kind == "scout":
        return ("The scout read this task before any spend and found it asks for changes to "
                "files the agents may not edit. Make that change in a human-reviewed PR or "
                "reword the issue (editing it restarts the task), or add the `scout:skip` "
                "label if the scout misread it, then remove `needs-human`. Removing "
                "`needs-human` alone pauses it again. `scout:skip` skips only this free "
                "check: the agents still cannot edit protected files.")
    if kind == "impossible":
        return ("A test the agents may not edit kept failing for builders from two vendors, "
                "so the task cannot be finished as written and no further vendor was tried. "
                "A maintainer can change that test or the issue in a human-reviewed PR, or "
                "narrow the issue, then remove `needs-human`. See docs/lessons/.")
    if kind == "builders-exhausted":
        return ("A maintainer can narrow or split the issue, or raise its budget with a "
                "`Budget: $N` line, then remove `needs-human`.")
    if kind == "budget":
        return ("Its spend so far is in the signed journal. A maintainer can raise its budget "
                "with a `Budget: $N` line in the issue, then remove `needs-human`; the stage "
                "starts again where it stopped.")
    if kind == "stage-stalled":
        error = str(report.get("error") or "")
        if "budget is spent" in error:
            return ("The vendor at this stage stopped on one signed empty or unreadable reply, or "
                    "used its attempts for another reason (the real reason is above), and the task's budget was spent before the stage could be "
                    "handed to another independent vendor. Nothing was rejected. A maintainer can "
                    "raise its budget with a `Budget: $N` line, then remove `needs-human`: the "
                    "stage is then handed on.")
        why = ("the stage reached its reassignment limit" if "reassignment limit" in error else
               "it was already handed on once in this round" if "handed on once" in error else
               "no other vendor is still independent of this change")
        return ("The vendor at this stage stopped on one signed empty or unreadable reply, or "
                f"used its attempts for another reason (the real reason is above), and {why}, so it was not handed on. Nothing was rejected: "
                "the built change is intact. Removing `needs-human` alone will not restart it. "
                "A maintainer can close the PR to start afresh (the agents rebuild it, and the "
                "stages fall to vendors in a new order), or narrow the issue.")
    if kind == "reviews-exhausted":
        return ("Every review round and any recruited builder has been used, so removing "
                "`needs-human` alone will not restart it. A maintainer can read the "
                "rejection findings on the PR, then close the PR to start afresh, or narrow "
                "the issue.")
    if kind == "budget":
        return ("Its work so far is kept and the stopped attempt is not counted. A maintainer "
                "can raise its budget with a `Budget: $N` line (or wait for the weekly "
                "budget to reset), then remove `needs-human` to resume at the same stage.")
    return ("A maintainer can review the branch and PR, then remove `needs-human` "
            "(or close the PR) to let it continue.")


def _advance_autonomously(gh, advance, issue: int) -> dict:
    """Retry a failed stage within the journal's attempt bound, then hand the
    task to a human with a visible label instead of retrying forever."""
    from .github_app import AppAuthError
    from .handover import (MAX_ATTEMPTS, MAX_FAILOVERS, MAX_REASSIGNS, MAX_RECRUITS,
                           MAX_ROUNDS, RECRUIT_ROUNDS)
    report: dict = {}
    rounds = MAX_ROUNDS + MAX_RECRUITS * RECRUIT_ROUNDS
    try:
        # Each review stage handed on in a round adds its own attempts (3 stages).
        for _ in range(MAX_ATTEMPTS * (rounds + MAX_FAILOVERS + 3 * MAX_REASSIGNS * rounds)
                       + MAX_RECRUITS + MAX_FAILOVERS + 3 * MAX_REASSIGNS * rounds):
            report = advance()
            if not report.get("stage_failed"):
                break
    except AppAuthError as exc:
        # Runtime-generated reasons only; never model or issue text.
        report = {**report, "error": str(exc)}
        if transient(exc):
            return report  # a transient API failure: the next wake retries
        report["needs_human"] = True
        try:
            gh.write("POST", f"/issues/{issue}/labels", {"labels": ["needs-human"]})
            gh.write("POST", f"/issues/{issue}/comments", {"body": (
                f"Ledger's Lab paused this task: {exc}. {pause_advice(report)}\n\n"
                f"<!-- ll-pause {pause_class(report)} -->")})
        except AppAuthError:
            report["needs_human_label_failed"] = True
    return report


def transient(exc: BaseException) -> bool:
    """A GitHub outage or rate limit, or a network failure: worth retrying.
    A failed write also quotes GitHub's answer after the status; only the status
    decides, never the quoted text."""
    import re

    return isinstance(exc, OSError) or bool(
        re.fullmatch(r"GitHub \w+ returned HTTP (5\d\d|429)(: .*)?", str(exc)))


def discover_with_retry(find, sleep=None, waits=(5, 20)):
    """Discovery is read-only and free, so a transient failure is retried in
    the run a bounded number of times before it is reported."""
    for wait in (*waits, None):
        try:
            return find()
        except Exception as exc:
            if wait is None or not transient(exc):
                raise
            (sleep or time.sleep)(wait)


def cmd_run(args) -> int:
    """Autonomous execution. ``--discover`` lists eligible work (free, read-only);
    ``--issue N`` advances one task with the three-vendor cycle (paid)."""
    from .autonomous import SettingsError, apply, discover, settings
    from .github_app import InstallationClient
    from .providers import urllib_transport
    try:
        control = settings()
    except SettingsError as exc:
        _emit({"error": str(exc)})
        return 2
    if args.discover:
        out = {"on": control["on"], "parallel": control["parallel"], "tasks": [],
               "trusted_ids_configured": bool(control["trusted_ids"])}
        if os.environ.get("LEDGERSLAB_EXECUTOR") == "worker":
            # The durable worker owns execution: the workflow stands down so
            # a task never has two executors.
            _emit({**out, "executor": "worker"})
            return 0
        if control["on"]:
            repo = os.environ.get("LEDGERSLAB_REPOSITORY", "")
            reader = InstallationClient(os.environ.get("GITHUB_TOKEN", ""), {}, urllib_transport)
            reader.repo, reader.base = repo, reader.repo_path(repo)
            try:
                out.update(discover_with_retry(
                    lambda: discover(reader, set(control["trusted_ids"]), stopped=_env_stop())))
                from .workforce import execution_window
                out = execution_window(out, control["weekly_usd"], control["parallel"])
                # Actions requires a positive matrix width even when work is skipped.
                out["parallel"] = max(1, out["teams"])
            except AppAuthError as exc:  # "GitHub GET returned HTTP <status>"
                if transient(exc):
                    # Still failing after the in-run retries: say so, so the
                    # workflow schedules one bounded requeue instead of stalling.
                    _emit({**out, "error": str(exc)[:120], "transient": True})
                    return 3
                _emit({**out, "error": str(exc)[:120]})
                return 2
            except OSError as exc:  # a network failure reaching GitHub
                _emit({**out, "error": type(exc).__name__, "transient": True})
                return 3
            except Exception as exc:  # report the type only
                _emit({**out, "error": type(exc).__name__})
                return 2
        _emit(out)
        return 0
    if not control["on"]:
        _emit({"switched_off": True})
        return 0
    apply(control)
    args.autonomous, args.preflight, args.approved_digest = True, False, None
    return cmd_dispatch(args)


def cmd_missions(args) -> int:
    """Quadrahelm missions on connected repositories (``mission_run``).
    ``--discover`` lists approved tasks (free); ``--mission M --issue N``
    advances one of them (paid, writes; never merges)."""
    import fcntl

    from .autonomous import SettingsError, apply, settings
    from .budget import WEEK_SECONDS
    from .caliber import open_flag
    from .control import gate_from_env
    from .github_app import InstallationClient, write_client
    from .handover import approved_issue
    from .live_pilot import advance_pilot
    from .mission_records import RecordError
    from .mission_run import (MissionConfig, discover, installation_for, policy_for, project_for,
                              record_for, verify_context, week_spend)
    from .pilot_gates import verify_branch_rules
    from .pilot_spend import pilot_providers
    from .providers import urllib_transport

    try:
        control = settings()
        cfg = MissionConfig()
    except (SettingsError, ValueError) as exc:
        _emit({"error": str(exc)})
        return 2
    reader = InstallationClient(os.environ.get("GITHUB_TOKEN", ""), {}, urllib_transport)

    def blocked() -> str | None:
        """The administrator's switches: off, LEDGERSLAB_STOP, master stop."""
        if not control["on"] or _env_stop():
            return "switched off"
        gate = gate_from_env(os.environ, reader)
        return gate.execution_block() if gate is not None else None

    if args.discover:
        why = blocked()
        if why:
            _emit({"on": False, "tasks": [], "reason": why[:80]})
            return 0
        try:
            tasks = discover(cfg, reader)
        except (RecordError, AppAuthError, OSError, RuntimeError) as exc:
            _emit({"error": str(exc)[:160], "tasks": []})
            return 2
        _emit({"on": True, "tasks": [f"{t['mission']}:{t['issue']}" for t in tasks][:50]})
        return 0
    why = blocked()
    if why:
        _emit({"switched_off": True, "reason": why[:80]})
        return 0
    if os.environ.get("LEDGERSLAB_PAID_CALLS") != "enabled":
        _emit({"error": "paid calls disabled"})
        return 2
    if not (args.issue and args.issue > 0) or not 1 <= args.max_steps <= 40 \
            or not 1 <= args.ci_timeout <= 1200:
        _emit({"error": "--issue must be positive, --max-steps 1-40, --ci-timeout 1-1200"})
        return 2
    if args.state == ":memory:":
        _emit({"error": "missions need a ledger file (--state), not :memory:"})
        return 2
    apply(control)          # models, key label and Ledger's Lab's own weekly ceiling
    store = lock = None
    try:
        verify_context(os.environ)
        records = cfg.records(reader)
        rec, task = record_for(cfg, reader, args.mission, args.issue)
        secret = os.environ.get("LEDGERSLAB_PILOT_HANDOVER_KEY", "").encode()
        if len(secret) < 32:
            raise ValueError("configure a dedicated pilot handover signing secret")
        project = project_for(rec, os.environ.get("LEDGERSLAB_TEST_IMAGE"))
        app = cfg.app()
        installation = installation_for(app, rec)
        gh = write_client(app, installation, rec["repository"])
        logging.getLogger().handlers[0].addFilter(Redactor(gh.secret_values()))
        login = app.app()["slug"] + "[bot]"
        verify_branch_rules(gh, project)          # a person merges; checks required; no bypass
        if open_flag(gh, "team:stop"):
            _emit({"stopped": True})
            return 0
        authors = {task["author_id"]}
        approved_issue(gh, args.issue, task["digest"], authors)   # unchanged since approval
        policy = policy_for(rec, BudgetPolicy.from_env())
        lock = open(os.path.realpath(args.state) + ".missions.lock", "a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("another mission pass owns this ledger") from None
        store = Store(args.state, lease_ttl=3600)
        started = store.clock()
        # Spend that carries across runs: every mission task on this
        # repository, from its signed journal, over the past week.
        earlier = week_spend(gh, [r for r in records.values()
                                  if r["repository"] == rec["repository"]],
                             login, secret, started - WEEK_SECONDS)
        cap = policy.weekly_cap
        if earlier >= cap:
            _emit({"error": "the project's weekly budget is spent", "mission": rec["mission"]})
            return 0
        # This run's ledger may spend only what is left of the week.
        import dataclasses as _dc
        policy = _dc.replace(policy, weekly_usd=round(cap - earlier, 4))
        budget = Budget(store, policy, prices={})
        loaded = []

        def week_total() -> float:
            return earlier + budget.spent(since=started - 1)

        def load_providers(*, workforce):
            if workforce:
                raise AppAuthError("missions require the three pilot models")
            if week_total() >= cap:
                raise ValueError("weekly budget exhausted")
            loaded[:] = pilot_providers(os.environ, budget, workforce=False)
            return loaded

        def reserve(usd):
            if not loaded or week_total() + usd > cap:
                return False
            try:
                return loaded[0].verify_cap() >= usd
            except ProviderError:
                return False

        def still_approved() -> bool:
            """Re-read the signed records: a stop reaches a running task at its
            next stage. Unreadable counts as stopped."""
            try:
                live = cfg.records(reader).get(rec["mission"])
            except (RecordError, AppAuthError, OSError, RuntimeError):
                return False
            return bool(live) and not live["stopped"] and blocked() is None

        report = _advance_autonomously(
            gh, lambda: advance_pilot(gh, load_providers, store, login, project, args.issue,
                                      task["digest"], authors, secret, args.max_steps,
                                      args.ci_timeout, autonomous=True, reserve=reserve,
                                      lessons=True, mission_cap_usd=task["cap_usd"],
                                      mission_live=still_approved),
            args.issue)
        report["mission"], report["weekly_cap_usd"] = rec["mission"], cap
        report["week_spent_usd"] = round(week_total(), 4)
        _emit(report)
        return 2 if report.get("stage_failed") or report.get("error") else 0
    except (AppAuthError, RecordError, ValueError, ProviderError, OSError, RuntimeError) as exc:
        _emit({"error": str(exc)[:200]})
        return 2
    finally:
        if store is not None:
            try:
                store.db.close()
            except Exception:
                pass
        if lock is not None:
            lock.close()


def cmd_tower(args) -> int:
    from .github_app import InstallationClient
    from .pilot_telemetry import caliber_pilot_usage
    from .projects import CALIBER_CHECKS, configured_projects
    from .providers import urllib_transport
    from .tower import Tower, serve_tower

    token = os.environ.get("LEDGERSLAB_TOWER_TOKEN", "")
    focus, history = {}, {}
    try:
        projects = configured_projects()
        policy = BudgetPolicy.from_env()
        for name, prefix in (("Ledger’s Lab", "LEDGERSLAB"), ("Caliber", "CALIBER"), ("Arena", "ARENA")):
            raw = os.environ.get(f"{prefix}_TOWER_FOCUS", "")
            if raw and projects[name]:
                focus[name] = tuple(int(number) for number in raw.split(","))
    except ValueError as exc:
        _emit({"error": str(exc)})
        return 2
    from .jarvis import PublicReader
    reader_kind = "token" if token else "anonymous (public repositories only, rate-limited)"
    reader = InstallationClient(token, {}, urllib_transport) if token else PublicReader()
    pilot_run = os.environ.get("LEDGERSLAB_PILOT_RUN", "")
    if reader and pilot_run and projects["Ledger’s Lab"] and projects["Caliber"]:
        history["Caliber"] = caliber_pilot_usage(reader, projects["Ledger’s Lab"], pilot_run)
    checks = {"Ledger’s Lab": {"tests"}, "Caliber": CALIBER_CHECKS,
              "Arena": {part.strip() for part in os.environ.get(
                  "ARENA_REQUIRED_CHECKS", "").split(",") if part.strip()}}
    try:
        centre = _control_centre(args.state)
        hosting, host, port, public_host = None, args.host, args.port, None
        if args.hosted:
            from .hosting import LedgerImporter, SessionAuth
            if centre is None or not centre.auth.configured:
                missing = [name for name, ok in (
                    ("LEDGERSLAB_CONTROL_DB", centre is not None),
                    ("LEDGERSLAB_ADMIN_TOKEN", centre is not None and centre.auth.configured)) if not ok]
                _emit({"error": "hosted mode needs LEDGERSLAB_CONTROL_DB and an administrator "
                                "password (LEDGERSLAB_ADMIN_TOKEN, 12+ characters); serving the "
                                "setup page only", "missing": missing})
                from .tower import serve_setup
                serve_setup(int(os.environ.get("PORT", args.port)), missing, _public_hosts())
                return 2
            secret = os.environ.get("LEDGERSLAB_TOWER_INGEST_SECRET", "").encode()
            from .providers import urllib_transport as _transport
            from .team import team_from_env
            from .hosting import session_secret_from_env
            hosting = {"session": SessionAuth(secret=session_secret_from_env(os.environ)),
                       "auth": centre.auth, "secure": True,
                       "importer": LedgerImporter(args.state) if len(secret) >= 32 else None,
                       "ingest_secret": secret,
                       # Invite-only GitHub sign-in (#166): off unless switched on.
                       "team": team_from_env(args.state, _transport)}
            host, port = "0.0.0.0", int(os.environ.get("PORT", args.port))
            public_host = _public_hosts()
            if not public_host:
                raise ValueError("hosted mode needs LEDGERSLAB_TOWER_HOST or RENDER_EXTERNAL_HOSTNAME")
        tower = Tower(args.state, projects, reader, required_checks=checks, focus_issues=focus,
                      budget_policy=policy, historical_usage=history,
                      refresh_seconds=45 if token else 90)
        jarvis, voice = _jarvis(args.state, tower, reader, reader_kind, centre, bool(token))
        serve_tower(tower, host, port, centre, hosting, public_host, jarvis, voice)
    except KeyboardInterrupt:
        pass
    except ValueError as exc:
        _emit({"error": str(exc)})
        return 2
    return 0


def _public_hosts():
    """Every public hostname hosted mode answers on: LEDGERSLAB_TOWER_HOST
    (one name or a comma-separated list, such as a custom domain) plus
    RENDER_EXTERNAL_HOSTNAME, so the platform address keeps working while
    a custom domain is switched on. Returned comma-joined, or None."""
    names = []
    for value in (os.environ.get("LEDGERSLAB_TOWER_HOST", ""),
                  os.environ.get("RENDER_EXTERNAL_HOSTNAME", "")):
        for part in value.split(","):
            part = part.strip().lower()
            if part and part not in names:
                names.append(part)
    return ",".join(names) or None


def _jarvis(state_path, tower, reader, reader_kind, centre, has_token):
    """Quadrahelm over the Tower. Writes need LEDGERSLAB_JARVIS_TOKEN (or the
    control publish token): a fine-grained token with Issues read and write
    on Ledger's Lab only. Voice needs ELEVENLABS_API_KEY. All optional."""
    if os.environ.get("JARVIS", "on").lower() in ("off", "0", "false"):
        return None, None
    from .jarvis import EventLog, IssueWriter, Jarvis, configured_models, default_event_path
    from .jarvis_commands import Assistant
    from .jarvis_voice import Voice
    from .providers import urllib_transport
    writer = None
    write_token = (os.environ.get("LEDGERSLAB_JARVIS_TOKEN")
                   or os.environ.get("LEDGERSLAB_CONTROL_PUBLISH_TOKEN") or "")
    repository = tower.projects.get("Ledger’s Lab")
    if write_token and repository:
        writer = IssueWriter(write_token, repository, urllib_transport)
    key = os.environ.get("LEDGERSLAB_PILOT_HANDOVER_KEY", "").encode() or None
    jarvis = Jarvis(tower, EventLog(default_event_path(state_path)), reader=reader, writer=writer,
                    centre=centre, handover_key=key if key and len(key) >= 32 else None,
                    configured_models=configured_models(), reader_kind=reader_kind,
                    poll_seconds=20 if has_token else 75,
                    assistant=Assistant.from_env(urllib_transport, _assistant_budget(state_path)),
                    bot_login=os.environ.get("LEDGERSLAB_PILOT_BOT_LOGIN") or None)
    from .jarvis_brain import Brain
    jarvis.brain = Brain(urllib_transport)  # used only when a language model is configured
    from .jarvis_missions import from_env as missions_from_env
    try:
        jarvis.missions = missions_from_env(jarvis.events)
        if jarvis.missions is not None:
            jarvis.missions.ledger = state_path      # runs pushed by the mission runner
    except Exception as exc:  # missions are optional; Quadrahelm still runs
        _emit({"warning": "missions unavailable", "reason": type(exc).__name__})
    jarvis.start()
    return jarvis, Voice(urllib_transport)


def _assistant_budget(state_path):
    """The shared spend controls for Quadrahelm's optional language model: the
    Tower's ledger plus the configured control gate (kill switches, model
    registry, budgets). None, and so no assistant, if they cannot be opened."""
    configured = lambda *names: all((os.environ.get(n) or "").strip() for n in names)
    if not (configured("AJ_LLM_LAYER_URL", "AJ_LLM_LAYER_KEY")
            or configured("JARVIS_OPENROUTER_KEY", "JARVIS_MODEL")):
        return None
    from .store import Store
    try:
        return Budget(Store(state_path), BudgetPolicy.from_env())
    except Exception as exc:  # fail closed: no assistant without its controls
        _emit({"warning": "assistant disabled: spend controls unavailable",
               "reason": type(exc).__name__})
        return None


def _control_centre(state_path):
    """The administrator control centre, when LEDGERSLAB_CONTROL_DB is set.
    The admin token digest and the GitHub publisher token stay server-side."""
    from .budget import DEFAULT_PRICES
    from .control import LocalControlStore
    from .control_centre import AdminAuth, ControlCentre, Publisher
    from .providers import urllib_transport
    path = os.environ.get("LEDGERSLAB_CONTROL_DB")
    if not path:
        return None
    publisher = None
    issue, key = os.environ.get("LEDGERSLAB_CONTROL_ISSUE"), os.environ.get("LEDGERSLAB_CONTROL_KEY", "")
    token = os.environ.get("LEDGERSLAB_CONTROL_PUBLISH_TOKEN", "")
    if issue and key and token:
        repo = (os.environ.get("LEDGERSLAB_CONTROL_REPOSITORY")
                or os.environ.get("LEDGERSLAB_REPOSITORY") or "LedgersLabAI/ledgerslab")
        publisher = Publisher(urllib_transport, repo, int(issue), key.encode(), token)
    models = [f"{p}/{m}" for p, m in DEFAULT_PRICES]
    models += [f"openrouter/{m.strip()}" for m in os.environ.get(
        "LEDGERSLAB_PILOT_MODELS", "").split(",") if m.strip()]
    store = LocalControlStore(path)
    if publisher is not None:
        _restore_controls(store, publisher.repository, int(issue), key.encode(), token)
    from .hosting import admin_secret_digest
    return ControlCentre(store, state_path, AdminAuth(admin_secret_digest()),
                         publisher=publisher, known_models=models)


def _restore_controls(store, repository, issue, key, token):
    """A fresh control store (for example after a host restart without a
    persistent disk) takes the newest signed record from the control issue,
    so a restart never resets or relaxes the administrator's controls."""
    from .control import ControlUnavailable, GitHubControlSource
    from .github_app import InstallationClient
    from .providers import urllib_transport
    if store.current()[0] != 1:
        return
    ids = {int(x) for x in re.findall(r"\d+", os.environ.get("LEDGERSLAB_CONTROL_TRUSTED_IDS", ""))}
    try:
        source = GitHubControlSource(InstallationClient(token, {}, urllib_transport), repository,
                                     issue, ids, key)
        _, state = source.current()
    except (ControlUnavailable, ValueError) as exc:
        logging.getLogger("ledgerslab").warning("control restore skipped: %s", type(exc).__name__)
        return
    store.restore(state, "restore", "restored from the signed control issue")


def cmd_ledger_push(args) -> int:
    """Send this run's ledger to the hosted Control Tower (signed). Skipped
    when no dashboard is configured; never sends credentials or prompts."""
    from .hosting import push_ledger
    from .providers import urllib_transport
    url = os.environ.get("LEDGERSLAB_TOWER_INGEST_URL", "").strip()
    if not url:
        _emit({"skipped": "LEDGERSLAB_TOWER_INGEST_URL not configured"})
        return 0
    if not os.path.isfile(args.state):
        _emit({"skipped": "no ledger for this run"})
        return 0
    source = "/".join(filter(None, (os.environ.get("GITHUB_WORKFLOW"),
                                    os.environ.get("GITHUB_RUN_ID"),
                                    os.environ.get("GITHUB_RUN_ATTEMPT"))))
    try:
        result = push_ledger(args.state, url,
                             os.environ.get("LEDGERSLAB_TOWER_INGEST_SECRET", "").encode(),
                             source, urllib_transport)
    except (ValueError, RuntimeError, OSError) as exc:
        _emit({"pushed": False, "error": str(exc)[:200]})
        return 2
    _emit({"pushed": True, **result})
    return 0


def cmd_control(args) -> int:
    """Administrator controls from the command line (same store and rules
    as the dashboard)."""
    from .control import ControlError, ControlUnavailable, LocalControlStore
    path = os.environ.get("LEDGERSLAB_CONTROL_DB")
    if not path:
        _emit({"error": "LEDGERSLAB_CONTROL_DB not configured"})
        return 2
    store = LocalControlStore(path)
    try:
        if args.action == "show":
            version, state = store.current()
            _emit({"version": version, "state": state,
                   "open_cancellations": store.cancellations(open_only=True)})
            return 0
        change = json.loads(args.change)
        version = store.update(change, "cli:" + os.environ.get("USER", "administrator"),
                               args.reason, args.expected_version)
        _emit({"version": version})
        return 0
    except (ControlError, ControlUnavailable, ValueError) as exc:
        _emit({"error": str(exc)})
        return 2


def cmd_qa(args) -> int:
    """Quadrahelm QA (#220): review every open pull request into staging, fix
    what an independent reviewer finds, and review again until it passes.
    Paid: only from the approved workflow on main, only when switched on."""
    from .caliber import open_flag
    from .github_app import select_installation, write_client
    from .pilot_gates import verify_github_gates, verify_pilot_installation, verify_workflow_context
    from .projects import dispatch_project
    from . import qa, qa_repos
    if os.environ.get("LEDGERSLAB_QA", "").strip().lower() != "on":
        _emit({"qa": "off", "hint": "set the repository variable LEDGERSLAB_QA to on"})
        return 0
    pending_only = bool(getattr(args, "pending_only", False))
    if not pending_only and os.environ.get("LEDGERSLAB_PAID_CALLS") != "enabled":
        _emit({"error": "paid calls disabled"})
        return 2
    if _env_stop():
        _emit({"stopped": True})
        return 0
    try:
        from .autonomous import SettingsError, apply, settings
        project = dispatch_project("ledgerslab")
        verify_workflow_context(os.environ, project.repository, autonomous=True)
        try:
            apply(settings())   # the single LEDGERSLAB control, as the agent pipeline reads it
        except SettingsError as exc:
            raise ValueError(str(exc)) from None
        policy = BudgetPolicy.from_env()
        if not policy or not policy.weekly_cap or not math.isfinite(policy.weekly_cap):
            raise ValueError("QA requires a positive weekly_usd budget")
        raw = os.environ.get("LEDGERSLAB_PILOT_TRUSTED_AUTHOR_IDS", "")
        if not re.fullmatch(r"[1-9][0-9]*(?:,[1-9][0-9]*)*", raw):
            raise ValueError("configure explicit trusted author IDs")
        trusted = {int(v) for v in raw.split(",")}
        secret = os.environ.get("LEDGERSLAB_PILOT_HANDOVER_KEY", "").encode()
        if len(secret) < 32:
            raise ValueError("configure the pilot handover signing secret")
        app = GitHubApp(os.environ.get("LEDGERSLAB_PILOT_APP_ID", ""),
                        os.environ.get("LEDGERSLAB_PILOT_APP_PRIVATE_KEY", ""))
        installation = select_installation(app, os.environ.get("LEDGERSLAB_PILOT_INSTALLATION_ID"))
        verify_pilot_installation(app, installation, project.repository)
        gh = write_client(app, installation, project.repository,
                          contents_write=not pending_only,     # showing a status never changes code (R9-F3)
                          statuses_write=(os.environ.get("LEDGERSLAB_QA", "").strip().lower() == "on"
                                          and os.environ.get("LEDGERSLAB_QA_STATUS", "on").strip().lower() != "off"))
        logging.getLogger().handlers[0].addFilter(Redactor(gh.secret_values()))
        login = app.app()["slug"] + "[bot]"
        gh.bot_login = login            # the status comment may be edited only when QA wrote it
        # Only the enabled QA publisher may remove QA's own labels.
        gh.qa_publisher = os.environ.get("LEDGERSLAB_QA_STATUS", "on").strip().lower() != "off"
        # The same gates as the agents' unattended dispatch, before anything is
        # spent: production (main) keeps its human merge gate with no bypass, and
        # the paid environment deploys only from the base branch.
        verify_github_gates(gh, project, per_run_approval=False)
        if open_flag(gh, "team:stop"):
            _emit({"stopped": True})
            return 0
        if pending_only:
            # Free: GitHub calls only, no provider, no budget, no workspace (R6-F2).
            if os.environ.get("LEDGERSLAB_QA_STATUS", "on").strip().lower() == "off":
                _emit({"qa": "status off"})
                return 0
            pctx = qa.Context(gh, login, secret, [], trusted, publish_status=True,
                              stopped=lambda: _env_stop() or open_flag(gh, "team:stop"),
                              per_pr_usd=args.per_pr_usd)
            _emit({"qa": qa.mark_pending(pctx, only=args.pr or None, branch=args.branch or None), "events": pctx.events})
            return 0
        if args.state == ":memory:":
            raise ValueError("paid QA requires a filesystem ledger")
        budget = qa_budget(args.state, policy)
        providers = qa_providers(os.environ, budget)
        from . import qa_repos as _qr
        if _qr.provider_mode(os.environ) == "ajllm":
            # The durable weekly ledger, not this runner's fresh qa.db (QA on #247, R3-F1),
            # and every configured repository's week, before any paid call, whatever
            # this run reviews: the accounting scope is not the review scope (R4-F1).
            qa_carry(os.environ, budget, gh, login, secret)
            qa_repos.carry_others(os.environ, budget, secret)
        else:
            qa_layer_week_fits(os.environ, budget, gh, login, secret)

        def make_ws(branch):
            from .workspace import Workspace
            ws = Workspace.clone(f"https://github.com/{project.repository}.git", branch,
                                 gh.git_auth_header(), gh.secret_values())
            ws.test_image = os.environ.get("LEDGERSLAB_TEST_IMAGE") or project.test_image
            if not ws.test_image:
                ws.remove()
                raise ValueError("the fixer runs tests only in the isolated test container")
            from .bench import is_held_out_path, names_held_out
            from .workspace import is_fixer_safeguard
            ws.governance = is_fixer_safeguard
            ws.hidden, ws.hidden_text = is_held_out_path, names_held_out
            return ws

        def make_agent(provider, ws):
            from .agent import Agent
            from .workspace import default_test_command
            return Agent(provider, ws, project.test_command or default_test_command(ws.root),
                         max_steps=args.max_steps, task_key="qa-fix")

        from .memory import Memory
        ctx = qa.Context(gh, login, secret, providers, trusted, make_ws=make_ws,
                         make_agent=make_agent, memory=Memory(gh, login, secret, trusted=trusted),
                         stopped=lambda: _env_stop() or open_flag(gh, "team:stop"),
                         gate=budget.control, per_pr_usd=args.per_pr_usd,
                         publish_status=os.environ.get("LEDGERSLAB_QA_STATUS", "on").strip().lower() != "off",
                         # Fallback fixers are allowed; how many run in one pass is bounded by
                         # the shared cap (chain), and the rest get their turn in a later pass.
                         fix_fallbacks=max(qa.FIX_FALLBACKS_PER_PASS, len(providers) - 2),
                         chain=qa.MAX_CHAIN,
                         ranking=[v.strip() for v in os.environ.get("LEDGERSLAB_QA_RANKING", "").split(",")
                                  if v.strip()])
        report = qa.run(ctx, only=args.pr or None)
        others = {}
        if sweeps_other_repositories(args, os.environ):
            # AJ's other repositories: review and comment only, through the AJ LLM Layer only.
            others = qa_repos.run_others(
                os.environ, budget=budget, trusted=trusted, secret=secret, per_pr_usd=args.per_pr_usd,
                stopped=lambda: _env_stop() or open_flag(gh, "team:stop"), gate=budget.control,
                redact=lambda values: logging.getLogger().handlers[0].addFilter(Redactor(values)))
    except (ValueError, AppAuthError, ProviderError, OSError) as exc:
        _emit({"error": str(exc)[:200]})
        return 2
    out, code = qa_outcome(report, others, ctx.events)
    _emit(out)
    return code


def qa_outcome(report, others, events) -> tuple[dict, int]:
    """The QA command's report and exit status."""
    out = {"qa": report, "other_repositories": others, "events": events}
    unpriced = unpriced_deferrals(report, others)
    if unpriced:
        # A review the budget cannot price never runs: a configuration fault,
        # reported as one and not as a quiet deferral (QA on #247, F1).
        out["error"] = f"{unpriced} review(s) deferred: the budget has no price for the model"
        return out, 2
    failed = sweep_errors(others)
    if failed:
        # Every repository is still tried and reported; a sweep with any error is
        # not reported as a success (QA on #247, R3-F4).
        out["error"] = f"{failed} other-repository result(s) ended in an error"
        return out, 2
    return out, 0


def qa_budget(state, policy):
    """The QA command's budget, as production builds it. Prices are loaded by
    the provider path in use: OpenRouter's live list, or the Layer's tiers."""
    from .budget import Budget
    from .store import Store
    return Budget(Store(state), policy, prices={})


def qa_carry(env, budget, gh, login, secret, *, now=None, transport=None) -> float:
    """Count what already spent this week against QA's weekly limit before
    anything new is spent: QA's own signed records on Ledger's Lab (earlier
    runs, whatever their runner) and the most the agents can spend this week.
    Fails closed: a week that cannot be read whole spends nothing (QA on #247,
    R3-F1). The OpenRouter route needs no carry: its key's weekly usage is
    checked before every call.

    One weekly budget in two fixed shares (R4-F2, R5-F1, R5-F2). The agents'
    share is ``agents_weekly_usd``, stated in the ``LEDGERSLAB`` setting and
    enforced by OpenRouter through their key's credit limit: every consumer of
    the key refuses one whose limit is above the share. Layer QA's share is the
    weekly budget minus it. Neither is derived from a key, so having no key yet,
    adding one mid-week, enlarging it, or switching QA between providers changes
    neither share, and the two together never pass the weekly budget. Without a
    stated share Layer QA spends nothing. The week is the key's when it resets
    weekly (Monday 00:00 UTC), otherwise the last 7 days."""
    import time as _time

    from . import qa
    from .pilot_spend import PilotOpenRouter, masked_key_matches, urllib_transport
    now = _time.time() if now is None else now
    key, label = env.get("LEDGERSLAB_PILOT_OPENROUTER_KEY"), env.get("LEDGERSLAB_PILOT_KEY_LABEL")
    agents, data = budget.policy.agents_weekly_usd, None
    if agents is None:
        raise ValueError("QA on the AJ LLM Layer needs agents_weekly_usd in LEDGERSLAB: the agents' fixed "
                         "share of the weekly budget")
    if key:
        if not label:
            raise ValueError("the agents' OpenRouter key needs its label to count its weekly usage")
        meta = PilotOpenRouter("openrouter/usage", budget, key, label, budget.policy.weekly_cap,
                               transport or urllib_transport)
        data = meta.metadata("/api/v1/key")
        if (not isinstance(data, dict) or (label not in (data.get("label"), data.get("name"))
                                           and not masked_key_matches(data.get("label"), key))):
            raise ValueError("the agents' OpenRouter key does not match LEDGERSLAB_PILOT_KEY_LABEL")
        if agents_week_ceiling(data) > agents:
            raise ValueError("the agents' OpenRouter key limit is above their share, agents_weekly_usd")
    # Layer QA's week: the key's week when it resets weekly, else 7 days.
    budget.week_start = layer_week_start((data or {}).get("limit_reset"), now)
    try:
        earlier = qa.weekly_spent(gh, login, secret, now, budget.week_start)
    except qa.QAError as exc:
        raise ValueError(f"QA's weekly spend could not be read: {exc}") from None
    budget.carry(earlier, "qa:ledgerslab")
    if agents:
        budget.carry(agents, "agents:openrouter")
    return round(earlier + agents, 4)


def qa_layer_week_fits(env, budget, gh, login, secret, *, now=None) -> float:
    """QA on OpenRouter spends from the agents' key, inside their share. What QA
    already spent on the Layer this week is Layer QA's side of the budget, and
    normally fits by construction. It is still read here, on every OpenRouter run
    with a weekly limit, so a share that was enlarged after the Layer spent is
    refused rather than letting the week pass its budget (QA on #247, R5-F1).
    With no stated share the key may use the whole week, so any Layer spend this
    week is refused: removing the share must not hide it (R6-F2). Raises
    ValueError when it does not fit or cannot be read."""
    import time as _time

    from . import qa, qa_repos
    share, cap = budget.policy.agents_weekly_usd, budget.policy.weekly_cap
    if cap is None:
        return 0.0                         # no weekly limit to pass
    share = cap if share is None else share
    now = _time.time() if now is None else now
    try:
        spent = qa.weekly_spent(gh, login, secret, now, route="ajllm")
    except qa.QAError as exc:
        raise ValueError(f"QA's weekly Layer spend could not be read: {exc}") from None
    spent += sum(qa_repos.week_elsewhere(env, secret, now=now, route="ajllm").values())
    if spent + share > cap + 1e-9:
        raise ValueError("agents_weekly_usd no longer fits: with what QA already spent on the Layer this "
                         "week it would pass the weekly budget (with no share stated, it is the whole week)")
    return round(spent, 4)


def agents_week_ceiling(data) -> float:
    """The most the agents' OpenRouter key can spend in one week: its credit
    limit, which OpenRouter enforces atomically per key period, not usage plus
    what is left (QA on #247, R5-F2).

    Only a key whose limit never resets, or resets weekly (Monday 00:00 UTC,
    OpenRouter), bounds one week; BYOK charges must count inside that limit.
    Raises ValueError when the key cannot bound the agents' week."""
    def amount(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0
    if not isinstance(data, dict):
        raise ValueError("the agents' OpenRouter key metadata is missing")
    limit, left = data.get("limit"), data.get("limit_remaining")
    if not (amount(limit) and limit > 0 and amount(left) and left <= limit):
        raise ValueError("the agents' OpenRouter key needs a credit limit to share the weekly budget")
    if not (amount(data.get("usage_weekly")) and amount(data.get("byok_usage_weekly"))):
        raise ValueError("the agents' OpenRouter weekly usage is missing")
    if data.get("include_byok_in_limit") is not True:
        raise ValueError("BYOK charges are outside the agents' key limit; the week cannot be bounded")
    if "limit_reset" not in data or data.get("limit_reset") not in (None, "weekly"):
        raise ValueError("the agents' key limit must reset weekly or never to share a weekly budget")
    return round(float(limit), 4)


def layer_week_start(reset, now: float) -> float | None:
    """Where Layer QA's week starts: with a weekly key, the same week as the
    key (Monday 00:00 UTC), so the agents' limit and Layer QA's share cover
    the same period; otherwise the last 7 days (None)."""
    if reset != "weekly":
        return None
    import datetime as _dt
    day = _dt.datetime.fromtimestamp(now, _dt.timezone.utc)
    monday = (day - _dt.timedelta(days=day.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return monday.timestamp()


def qa_providers(env, budget, transport=None):
    """OpenRouter as before, or AJ's own LLM Layer, one pinned vendor per reviewer."""
    from . import qa_repos
    if qa_repos.provider_mode(env) == "ajllm":
        return qa_repos.layer_providers(env, budget, "non_personal", transport=transport)
    from .pilot_spend import pilot_providers
    return pilot_providers(env, budget, qa=True)


def unpriced_deferrals(report, others) -> int:
    """How many pull requests were deferred because the budget had no price."""
    rows = list(report or []) + [r for rows in (others or {}).values() for r in (rows or [])]
    return sum(1 for r in rows if "no price for" in str(r.get("status", "")))


def sweep_errors(others) -> int:
    """How many results of the other-repository sweep ended in an error."""
    return sum(1 for rows in (others or {}).values() for r in (rows or []) if r.get("status") == "error")


def sweeps_other_repositories(args, env) -> bool:
    """AJ's other repositories are swept only when asked for explicitly
    (``--others``: the workflow passes it on scheduled runs and on a manual run
    with no pull request named), never on a run started by one pull request's
    CI, and never with ``--pr`` (QA on #247, R1-F2)."""
    return bool(getattr(args, "others", False) and not args.pr
                and (env.get("LEDGERSLAB_QA_REPOS") or "").strip())


def cmd_preflight(args) -> int:
    """Free, read-only: every setting the paid paths need, all problems in one go."""
    import os

    from .preflight import problems
    found = problems(os.environ)
    _emit({"ok": not found, "problems": found})
    return 1 if found else 0


def cmd_watchdog(args) -> int:
    from . import watchdog
    return watchdog.run(args.repo, dry_run=args.dry_run)


def cmd_worker(args) -> int:
    from pathlib import Path

    from . import worker
    try:
        cfg = worker.WorkerConfig(Path(args.state_dir).expanduser().resolve(), poll=args.poll,
                                  task_timeout=args.task_timeout * 60, max_steps=args.max_steps,
                                  ci_timeout=args.ci_timeout, update=not args.no_update)
    except ValueError as exc:
        _emit({"error": str(exc)})
        return 2
    return worker.run(cfg, once=args.once)


def cmd_economics(args) -> int:
    """Where the money went: spend, tokens and waste from the signed journals."""
    from .economics import read_records, summarise
    from .github_app import select_installation
    from .projects import dispatch_project
    try:
        issues = [int(x) for x in args.issues.split(",") if x.strip()] if args.issues else []
        if not issues and not 1 <= args.recent <= 200:
            raise ValueError("give --issues N,M or --recent 1-200")
        secret = os.environ.get("LEDGERSLAB_PILOT_HANDOVER_KEY", "").encode()
        if len(secret) < 32:
            raise ValueError("the report verifies signed records: set LEDGERSLAB_PILOT_HANDOVER_KEY")
        project = dispatch_project("ledgerslab")
        app = GitHubApp(os.environ.get("LEDGERSLAB_PILOT_APP_ID", ""),
                        os.environ.get("LEDGERSLAB_PILOT_APP_PRIVATE_KEY", ""))
        installation = select_installation(app, os.environ.get("LEDGERSLAB_PILOT_INSTALLATION_ID"))
        gh = app.readonly_token(installation, project.repository)
        gh.repo, gh.base = project.repository, gh.repo_path(project.repository)
        login = app.app()["slug"] + "[bot]"
        if not issues:
            found = gh.get(f"{gh.base}/issues?state=all&labels=agent-task&sort=updated"
                           f"&direction=desc&per_page={args.recent}")
            issues = [i["number"] for i in found if "pull_request" not in i]
        report = summarise({n: read_records(gh, n, login, secret) for n in issues})
    except (ValueError, AppAuthError, OSError) as exc:
        _emit({"error": str(exc)[:200]})
        return 2
    _emit(report)
    return 0


def cmd_bench(args) -> int:
    """The benchmark set (docs/benchmarks.md): run it, compare two runs or verify it."""
    from . import bench
    if args.bench_cmd == "verify":
        from subprocess import SubprocessError
        try:
            data = bench.manifest()
            bench.verify_freeze(data=data)
        except ValueError as exc:
            _emit({"ok": False, "error": str(exc)})
            return 1
        except (OSError, SubprocessError) as exc:   # its text may name an item
            _emit({"ok": False, "error": f"the benchmark cannot be checked: {type(exc).__name__}"})
            return 1
        _emit({"ok": True, "version": data["version"]})
        return 0
    if args.bench_cmd == "compare":
        try:
            base = json.loads(Path(args.base).read_text())
            candidate = json.loads(Path(args.candidate).read_text())
        except (OSError, ValueError) as exc:
            _emit({"error": f"cannot read results: {type(exc).__name__}"})
            return 2
        ok, problems = bench.compare(base, candidate, args.max_cost_rise, args.max_pass_drop)
        _emit({"ok": ok, "problems": problems})
        return 0 if ok else 1
    try:
        tasks = (bench.frozen_tasks("public", only=[t for t in args.tasks.split(",") if t] or None)
                 if args.suite in ("build", "all") else [])
        reviews = (bench.public_reviews(only=[c for c in args.reviews.split(",") if c] or None)
                   if args.suite in ("review", "all") else [])
    except (ValueError, OSError) as exc:
        _emit({"error": str(exc)[:200]})
        return 2
    if args.list:
        _emit({"tasks": [{"id": t.id, "size": t.size, "kind": t.kind} for t in tasks],
               "reviews": [{"id": c.id, "task": c.task, "expect": c.expect} for c in reviews]})
        return 0
    if not args.paid:
        _emit({"error": "a benchmark run calls paid models: pass --paid and --max-usd",
               "tasks": [t.id for t in tasks], "reviews": [c.id for c in reviews]})
        return 2
    from .budget import Budget, BudgetPolicy
    from .pilot_spend import pilot_providers
    from .providers import ProviderError
    # No hard-coded ceiling: the operator sets the cap, and the OpenRouter key's
    # own limit (verify_cap) still bounds it.
    if not (math.isfinite(args.max_usd) and args.max_usd > 0):
        _emit({"error": "--max-usd must be a positive number of US dollars"})
        return 2
    env = dict(os.environ)
    if args.models:
        env["LEDGERSLAB_PILOT_MODELS"] = args.models
    store = Store(args.state)
    budget = Budget(store, BudgetPolicy(total_usd=args.max_usd, weekly_usd=args.max_usd),
                    prices={})
    try:
        providers = pilot_providers(env, budget, bench=True)
    except (ProviderError, ValueError) as exc:
        _emit({"error": str(exc)[:200]})
        return 2
    report = bench.run_suite(tasks, providers, args.max_steps, env.get("LEDGERSLAB_TEST_IMAGE"),
                             reviews=reviews)
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2, sort_keys=True))
    _emit({"models": report["models"], "review_models": report["review_models"],
           "stopped": report["stopped"], "out": args.out})
    return 0


def cmd_rsi(args) -> int:
    """Self-improvement (docs/rsi.md). Exit 0: accepted; 1: rejected; 2: refused."""
    import subprocess

    from . import bench, rsi
    from .autonomous import SettingsError, apply, settings
    from .pilot_spend import pilot_providers
    try:
        rsi.require_enabled()          # before anything else is read or called
        bench.verify_freeze()          # held-out tasks, and the commits their pins name
        plan = rsi.prepare(args.baseline, args.candidate, args.runs, args.proposer, args.target)
        secret = os.environ.get("LEDGERSLAB_PILOT_HANDOVER_KEY", "").encode()
        if len(secret) < rsi.MIN_SECRET:
            raise ValueError("configure LEDGERSLAB_PILOT_HANDOVER_KEY: a scorecard must be signed")
        image = os.environ.get("LEDGERSLAB_TEST_IMAGE")
        if not image:
            raise ValueError("model-written code runs only in the isolated test container: "
                             "set LEDGERSLAB_TEST_IMAGE")
        if args.state == ":memory:":
            raise ValueError("a paid evaluation requires a filesystem ledger")
        apply(settings())   # the single LEDGERSLAB control, as the agent pipeline reads it
        budget = rsi.EvaluationBudget(Store(args.state), BudgetPolicy.from_env(), prices={})
        if not budget.enabled:
            raise ValueError("paid calls disabled")
        card = rsi.evaluate(plan, pilot_providers(os.environ, budget), budget, secret,
                            evaluator=args.evaluator, test_image=image)
    except rsi.Refused as exc:
        _emit({"refused": exc.reason, "rule": exc.rule})
        return 2
    except BudgetRefused as exc:
        _emit({"refused": str(exc)[:200], "rule": "QH-6"})
        return 2
    except (SettingsError, ProviderError, ValueError) as exc:
        _emit({"error": str(exc)[:200]})
        return 2
    except (OSError, subprocess.SubprocessError) as exc:
        # Their text can hold a path, and a path can name a held-out task.
        _emit({"error": f"the evaluation failed: {type(exc).__name__}"})
        return 2
    if args.out:
        Path(args.out).write_text(json.dumps(card, indent=2, sort_keys=True) + "\n")
    _emit(card)
    return 0 if card["verdict"] == "accept" else 1


def cmd_stop(args) -> int:
    _store(args).stop(args.scope, args.reason)
    _emit({"stopped": args.scope})
    return 0


def cmd_resume(args) -> int:
    _store(args).resume(args.scope)
    _emit({"resumed": args.scope})
    return 0


def _tenant_app() -> GitHubApp:
    return GitHubApp(os.environ.get("LEDGERSLAB_APP_ID") or os.environ.get("CALIBER_APP_ID", ""),
                     os.environ.get("LEDGERSLAB_APP_PRIVATE_KEY")
                     or os.environ.get("CALIBER_APP_PRIVATE_KEY", ""))


def _tenant_root() -> str:
    return os.environ.get("LEDGERSLAB_TENANT_ROOT") or ".ledgerslab"


def _tenant_errors(fn):
    def run(args) -> int:
        from .tenancy import TenantError
        try:
            return fn(args)
        except (AppAuthError, TenantError, ValueError) as exc:
            _emit({"error": str(exc) if isinstance(exc, (AppAuthError, TenantError))
                   else type(exc).__name__})
            return 2
    return run


@_tenant_errors
def cmd_tenants(args) -> int:
    from .tenancy import registry_from_env
    registry = registry_from_env()
    if args.action == "sync":
        _emit(registry.sync(_tenant_app()))
    elif args.action == "reconnect":
        if not args.installation:
            _emit({"error": "--installation required"})
            return 2
        tenant = registry.reconnect(_tenant_app(), args.installation, actor="cli")
        _emit({"reconnected": tenant.active, "repositories": len(tenant.repositories)})
    elif args.action == "list":
        _emit({"tenants": [{"installation": t.installation_id, "account_type": t.account_type,
                            "status": t.status, "repositories": len(t.repositories)}
                           for t in registry.tenants()]})
    else:
        if not args.installation:
            _emit({"error": "--installation required"})
            return 2
        registry.disconnect(args.installation, actor="cli", state_root=_tenant_root(),
                            purge=args.purge)
        _emit({"disconnected": True, "purged": bool(args.purge)})
    return 0


def _mission_summary(result: dict) -> dict:
    """Booleans only, for public workflow logs: nothing about a customer's
    backlog, security posture or governance gaps."""
    prof = result["profile"]
    return {"profile_built": True, "plan_built": True,
            "development_branch_found": bool(prof["development_branch"]),
            "instruction_files_found": bool(prof["instruction_files"])}


@_tenant_errors
def cmd_mission(args) -> int:
    from .onboarding import submit_mission
    from .tenancy import CredentialBroker, registry_from_env
    registry = registry_from_env()
    iid = args.installation or registry.installation_for(args.repo)
    client = CredentialBroker(_tenant_app(), registry).reader(iid, args.repo)
    result = submit_mission(client, registry, iid, args.repo, args.text,
                            actor="cli", state_root=_tenant_root(), max_tasks=args.max_tasks)
    _emit(_mission_summary(result) if args.summary
          else {"mission": result["mission"], "plan": result["plan"]})
    return 0


def main(argv=None) -> int:
    _setup_logging()
    ap = argparse.ArgumentParser(prog="python -m runtime")
    ap.add_argument("--state", default=os.environ.get("LEDGERSLAB_STATE", "ledgerslab.db"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("simulate")
    s.add_argument("--tasks", type=int, default=200)
    s.add_argument("--peers", type=int, default=5)
    s.set_defaults(fn=cmd_simulate)
    sub.add_parser("verify-caliber").set_defaults(fn=cmd_verify)
    s = sub.add_parser("smoke")
    s.add_argument("--providers", default="openai,anthropic,openrouter")
    s.add_argument("--max-tokens", type=int, default=256)
    s.set_defaults(fn=cmd_smoke)
    s = sub.add_parser("pilot")
    s.add_argument("--review", type=int, default=0, help="PRs to review with paid models")
    s.set_defaults(fn=cmd_pilot)
    s = sub.add_parser("serve", help="webhook endpoint feeding the dispatcher")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8080)
    s.add_argument("--peers", choices=("none", "simulated"), default="none",
                   help="none queues events only; simulated uses fake workers")
    s.add_argument("--peers-count", type=int, default=5)
    s.add_argument("--multi-tenant", action="store_true",
                   default=os.environ.get("LEDGERSLAB_MULTI_TENANT", "").lower() == "true",
                   help="GitHub App installations as isolated tenants (LEDGERSLAB_TENANT_ROOT)")
    s.set_defaults(fn=cmd_serve)
    sub.add_parser("recon", help="read-only toolchain scan (safe output)").set_defaults(
        fn=cmd_recon)
    s = sub.add_parser("agent", help="advance the agent-task issue (paid, writes)")
    s.add_argument("--max-steps", type=int)
    s.add_argument("--ci-timeout", type=int, default=1200)
    s.add_argument("--issue", type=int, help="advance this agent-task issue only (a person picked it, so discovery's trusted-author and claim checks are skipped)")
    s.add_argument("--slots", type=int, help="queue mode: must be 1 (serial; the spend ledger is per job)")
    s.add_argument("--slot", type=int, default=0, help="queue mode: this slot (0-based)")
    s.add_argument("--time-budget", type=int, default=4200,
                   help="queue mode: seconds before remaining tasks wait for the next run")
    s.set_defaults(fn=cmd_agent)
    s = sub.add_parser("dispatch", help="advance one approved Ledger’s Lab pilot task")
    s.add_argument("--issue", type=int, required=True, metavar="NUMBER")
    s.add_argument("--approved-digest", required=True, metavar="SHA256")
    s.add_argument("--preflight", action="store_true", help="verify permissions and billing without model calls")
    s.add_argument("--max-steps", type=int)
    s.add_argument("--ci-timeout", type=int, default=1200)
    s.set_defaults(fn=cmd_dispatch)
    s = sub.add_parser("run", help="autonomous execution: discover work or advance one issue")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--discover", action="store_true", help="list eligible issues (free)")
    g.add_argument("--issue", type=int, metavar="NUMBER", help="advance one issue (paid)")
    # Autonomous code tasks get 40 steps per agent run. Spend stays capped by
    # the task's own budget and the weekly ceiling, whatever the step count.
    s.add_argument("--max-steps", type=int)
    s.add_argument("--ci-timeout", type=int, default=900)
    s.set_defaults(fn=cmd_run)
    s = sub.add_parser("bench", help="the benchmark set: run models on fixed tasks, or compare "
                                     "two runs (docs/benchmarks.md)")
    bsub = s.add_subparsers(dest="bench_cmd", required=True)
    b = bsub.add_parser("run", help="run the benchmark (paid: --paid --max-usd)")
    b.add_argument("--suite", choices=("build", "review", "all"), default="all",
                   help="build tasks, review cases (planted defects and clean changes), or both")
    b.add_argument("--tasks", default="", help="comma-separated task ids (default: all)")
    b.add_argument("--reviews", default="", help="comma-separated review case ids (default: all)")
    b.add_argument("--models", default="", help="2 to 8 model ids from distinct vendors, comma-separated (default: LEDGERSLAB_PILOT_MODELS)")
    b.add_argument("--max-steps", type=int)
    b.add_argument("--max-usd", type=float, default=0.0, help="spending cap for this run")
    b.add_argument("--paid", action="store_true", help="allow paid model calls")
    b.add_argument("--list", action="store_true", help="list the tasks and stop")
    b.add_argument("--out", default="", help="write the full results here (JSON)")
    bsub.add_parser("verify", help="check every task and review case, held-out ones too, against "
                                   "bench/manifest.json and the commits it names (free; full clone)")
    b = bsub.add_parser("compare", help="fail (exit 1) if a candidate run is worse than a base run")
    b.add_argument("base")
    b.add_argument("candidate")
    b.add_argument("--max-cost-rise", type=float, default=0.2)
    b.add_argument("--max-pass-drop", type=float, default=0.0)
    s.set_defaults(fn=cmd_bench)
    s = sub.add_parser("rsi", help="self-improvement: score a proposed agent version "
                                   "(docs/rsi.md; off unless LEDGERSLAB_SELF_IMPROVE=on)")
    rsub = s.add_subparsers(dest="rsi_cmd", required=True)
    r = rsub.add_parser("evaluate", help="baseline against candidate on the held-out set (paid)")
    r.add_argument("--baseline", required=True, metavar="TAG", help="agent version, such as agents-v1")
    r.add_argument("--candidate", required=True, metavar="SHA", help="commit with the proposed agents/")
    r.add_argument("--runs", type=int, default=3, help="runs of each version (at least 3)")
    r.add_argument("--proposer", metavar="VENDOR",
                   help="who proposed it (default: the commit's Proposer-Vendor line)")
    r.add_argument("--evaluator", metavar="VENDOR",
                   help="who judges it (default: the first configured vendor but the proposer)")
    r.add_argument("--target", default="cost_per_success_usd", help="the metric that must improve")
    r.add_argument("--out", default="", help="also write the signed scorecard here (JSON)")
    s.set_defaults(fn=cmd_rsi)
    s = sub.add_parser("worker", help="durable worker: run autonomous tasks continuously "
                                      "(LEDGERSLAB_EXECUTOR=worker; docs/worker.md)")
    s.add_argument("--state-dir", default=os.environ.get("LEDGERSLAB_WORKER_STATE",
                                                         "~/.ledgerslab-worker"))
    s.add_argument("--poll", type=float, default=300, help="seconds between passes (30-3600)")
    s.add_argument("--task-timeout", type=float, default=240,
                   help="minutes one task may run (10-1440)")
    s.add_argument("--max-steps", type=int)
    s.add_argument("--ci-timeout", type=int, default=900)
    s.add_argument("--no-update", action="store_true",
                   help="exit when main moves (for hosts that redeploy) instead of updating")
    s.add_argument("--once", action="store_true", help="one pass, then wait for its tasks")
    s.set_defaults(fn=cmd_worker)
    s = sub.add_parser("economics", help="spend, tokens and waste by stage, vendor and model, "
                                         "from the signed journals")
    s.add_argument("--issues", default="", help="comma-separated issue numbers")
    s.add_argument("--recent", type=int, default=30, help="the newest N agent tasks (1-200)")
    s.set_defaults(fn=cmd_economics)
    s = sub.add_parser("missions", help="Quadrahelm missions on connected repositories")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--discover", action="store_true", help="list approved mission tasks (free)")
    g.add_argument("--mission", metavar="ID", help="advance one task of this mission (paid)")
    s.add_argument("--issue", type=int, default=0)
    s.add_argument("--max-steps", type=int)
    s.add_argument("--ci-timeout", type=int, default=900)
    s.set_defaults(fn=cmd_missions)
    s = sub.add_parser("tower", help="read-only engineering dashboard")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=3000)
    s.add_argument("--hosted", action="store_true",
                   help="public host with administrator sign-in and signed run ingest")
    s.set_defaults(fn=cmd_tower)
    sub.add_parser("ledger-push", help="send this run's ledger to the hosted Control Tower"
                   ).set_defaults(fn=cmd_ledger_push)
    sub.add_parser("usage", help="usage and estimated cost report").set_defaults(fn=cmd_usage)
    sub.add_parser("provider-limits",
                   help="check provider hard spending limits").set_defaults(fn=cmd_limits)
    s = sub.add_parser("control", help="administrator controls (kill switches, budgets, models)")
    s.add_argument("action", choices=("show", "change"))
    s.add_argument("--change", default="{}", help='JSON, e.g. \'{"master_stop": true}\'')
    s.add_argument("--reason", default="")
    s.add_argument("--expected-version", type=int, default=None)
    s.set_defaults(fn=cmd_control)
    s = sub.add_parser("tenants", help="multi-tenant GitHub App installations")
    s.add_argument("action", choices=("sync", "list", "disconnect", "reconnect"))
    s.add_argument("--installation", type=int)
    s.add_argument("--purge", action="store_true", help="also delete the tenant's private state")
    s.set_defaults(fn=cmd_tenants)
    s = sub.add_parser("mission", help="onboard an authorised repository and plan a mission")
    s.add_argument("--installation", type=int,
                   help="defaults to the one connected installation that authorised --repo")
    s.add_argument("--repo", required=True, metavar="OWNER/NAME")
    s.add_argument("--summary", action="store_true",
                   help="booleans only, safe for public logs")
    s.add_argument("--text", required=True)
    s.add_argument("--max-tasks", type=int, default=10)
    s.set_defaults(fn=cmd_mission)
    s = sub.add_parser("qa", help="Quadrahelm QA: review, fix and re-review open pull requests "
                       "(paid; approved workflow on main only)")
    s.add_argument("--pr", type=int, default=0, help="only this pull request")
    s.add_argument("--max-steps", type=int, default=20)
    s.add_argument("--per-pr-usd", type=float, default=3.0)
    s.add_argument("--others", action="store_true",
                   help="also review AJ's other repositories (LEDGERSLAB_QA_REPOS); scheduled and full manual runs only")
    s.add_argument("--branch", default="",
                   help="with --pending-only: only the pull request from this branch of the repository")
    s.add_argument("--pending-only", action="store_true",
                   help="free: show new heads as qa:pending (no model call)")
    s.set_defaults(fn=cmd_qa)
    sub.add_parser("preflight", help="free, read-only: checks every setting the paid paths "
                   "need and lists everything missing in one go").set_defaults(fn=cmd_preflight)
    s = sub.add_parser("watchdog", help="read-only health check; alerts a person outside GitHub")
    s.add_argument("--repo", default=os.environ.get("LEDGERSLAB_WATCHDOG_REPO",
                                                    "LedgersLabAI/ledgerslab"), metavar="OWNER/NAME")
    s.add_argument("--dry-run", action="store_true", help="print alerts without sending them")
    s.set_defaults(fn=cmd_watchdog)
    s = sub.add_parser("elastic", help="EAMAOL elastic layer: plan a team, show live agents, "
                       "or simulate workers (no model calls)")
    esub = s.add_subparsers(dest="elastic_cmd", required=True)
    e = esub.add_parser("plan", help="split an issue (JSON file) into sub-tasks and size the team")
    e.add_argument("issue_json")
    e.add_argument("--task", default=None)
    e.add_argument("--weekly-remaining", type=float, default=None)
    e = esub.add_parser("status", help="live agents and sub-tasks from the state database")
    e.add_argument("--task", default=None)
    e = esub.add_parser("simulate", help="fake workers drain one task; zero paid calls")
    e.add_argument("--workers", type=int, default=30)
    e.add_argument("--subtasks", type=int, default=30)
    # Real runs (paid): off until LEDGERSLAB_ELASTIC=on. See docs/eamaol-elastic.md.
    e = esub.add_parser("fanout", help="plan an issue into signed lanes for the GitHub matrix")
    e.add_argument("--issue", type=int, required=True)
    e.add_argument("--out", default=None)
    e = esub.add_parser("lane", help="one matrix job: run its sub-tasks with real agents")
    e.add_argument("--plan", required=True)
    e.add_argument("--sids", required=True)
    e.add_argument("--job", type=int, required=True)
    e.add_argument("--out", default=None)
    e = esub.add_parser("merge", help="combine every lane's signed results into one pull request")
    e.add_argument("--plan", required=True)
    e.add_argument("--results", required=True)
    e.add_argument("--out", default=None)
    e = esub.add_parser("enqueue", help="worker pool: plan an issue into the shared state")
    e.add_argument("--issue", type=int, required=True)
    e = esub.add_parser("worker", help="worker pool: one long-lived worker for one vendor")
    e.add_argument("--vendor", required=True)
    e.add_argument("--agent", required=True)
    e.add_argument("--task", default=None)
    e.add_argument("--poll", type=float, default=15.0)
    e.add_argument("--once", action="store_true")
    for name, what in (("stop", "stop elastic workers, wherever their queue is"),
                       ("resume", "lift a stop set with elastic stop")):
        e = esub.add_parser(name, help=what)
        e.add_argument("--scope", default="elastic",
                       help="elastic (all), peer:<agent> or vendor:<vendor>")
        e.add_argument("--reason", default="")

    def _elastic(a):
        if a.elastic_cmd in ("plan", "status", "simulate"):
            return __import__("runtime.elastic", fromlist=["cli"]).cli(a)
        return __import__("runtime.elastic_cli", fromlist=["cli"]).cli(a)
    s.set_defaults(fn=_elastic)
    for name, fn in (("stop", cmd_stop), ("resume", cmd_resume)):
        s = sub.add_parser(name)
        s.add_argument("--scope", default="global")
        s.add_argument("--reason", default="")
        s.set_defaults(fn=fn)
    # agents/harness.json sets every step limit.
    for command, limit in {"agent": "max_steps", "dispatch": "max_steps_pilot",
                           "run": "max_steps_autonomous", "worker": "max_steps_autonomous",
                           "missions": "max_steps_autonomous"}.items():
        sub.choices[command].set_defaults(max_steps=None, limit=limit)
    bsub.choices["run"].set_defaults(max_steps=None, limit="max_steps")
    args = ap.parse_args(argv)
    if getattr(args, "max_steps", 0) is None:
        from .agent_definition import current
        args.max_steps = current().harness[args.limit]
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
