"""Command line: python -m runtime <command>

  simulate          local simulation with fake workers (free)
  verify-caliber    GitHub App read-only verification (free; needs secrets)
  smoke             one bounded call per provider (paid; needs approved budget)
  pilot             read-only Caliber pilot: metrics (free), --review N (paid)
  stop / resume     set or clear a stop switch in the state database

Output is JSON containing booleans, counts and costs only.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys

from .budget import Budget, BudgetPolicy, BudgetRefused
from .github_app import AppAuthError, GitHubApp, verify_readonly
from .providers import ProviderError, Redactor, make_provider
from .store import Store

SECRET_ENVS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY",
               "CALIBER_APP_PRIVATE_KEY", "CALIBER_APP_ID", "CALIBER_INSTALLATION_ID",
               "CALIBER_REPOSITORY", "LEDGERSLAB_WEBHOOK_SECRET")


def _setup_logging():
    handler = logging.StreamHandler(sys.stderr)
    handler.addFilter(Redactor([os.environ.get(k, "") for k in SECRET_ENVS]))
    logging.basicConfig(level=logging.INFO, handlers=[handler])


def _emit(data: dict) -> None:
    text = json.dumps(data, indent=2, sort_keys=True)
    print(Redactor([os.environ.get(k, "") for k in SECRET_ENVS]).mask(text))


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


def cmd_smoke(args) -> int:
    if _env_stop():
        _emit({"stopped": True})
        return 3
    store = _store(args)
    budget = Budget(store, BudgetPolicy.from_env())
    results = {}
    for name in args.providers.split(","):
        p = make_provider(name, budget)
        try:
            c = p.complete("You are a connectivity check.", "Reply with exactly: OK",
                           max_tokens=args.max_tokens, task="smoke")
            results[name] = {"ok": True, "model": c.model, "vendor": c.vendor,
                             "replied_ok": "ok" in c.text.lower(),
                             "input_tokens": c.input_tokens, "output_tokens": c.output_tokens,
                             "cost_usd": round(c.cost_usd, 6)}
        except (BudgetRefused, ProviderError) as exc:
            results[name] = {"ok": False, "model": p.model, "error": str(exc)}
    results["total_spend_usd"] = round(budget.spent(), 6)
    _emit(results)
    return 0 if all(v["ok"] for k, v in results.items() if isinstance(v, dict)) else 2


def cmd_pilot(args) -> int:
    from .pilot import backlog_metrics, review_pilot
    if _env_stop():
        _emit({"stopped": True})
        return 3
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
        if len({p.vendor for p in providers}) < 3:
            _emit({"error": "three distinct underlying vendors required"})
            return 2
        out["review"] = review_pilot(client, repo, providers, budget, store,
                                     max_prs=args.review)
    _emit(out)
    return 0


def cmd_stop(args) -> int:
    _store(args).stop(args.scope, args.reason)
    _emit({"stopped": args.scope})
    return 0


def cmd_resume(args) -> int:
    _store(args).resume(args.scope)
    _emit({"resumed": args.scope})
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
    for name, fn in (("stop", cmd_stop), ("resume", cmd_resume)):
        s = sub.add_parser(name)
        s.add_argument("--scope", default="global")
        s.add_argument("--reason", default="")
        s.set_defaults(fn=fn)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
