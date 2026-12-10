"""Command line: python -m runtime <command>

  simulate          local simulation with fake workers (free)
  verify-caliber    GitHub App read-only verification (free; needs secrets)
  smoke             one bounded call per provider (paid; manual runs only)
  pilot             read-only Caliber pilot: metrics (free), --review N (paid)
  serve             webhook endpoint feeding the dispatcher (no paid peers)
  usage             usage and estimated cost from the local ledger
  provider-limits   check provider hard spending limits where readable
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
from .providers import ProviderError, Redactor, make_provider, provider_limit_status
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


def cmd_smoke(args) -> int:
    if _env_stop():
        _emit({"stopped": True})
        return 3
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
    disp = Dispatcher(store, team(args.peers_count)) if args.peers == "simulated" else None
    server = WebhookServer(store, disp, secret, args.host, args.port)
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
    try:
        out.update(advance(gh, providers, store, login, f"https://github.com/{repo}.git",
                           require_human=os.environ.get("LEDGERSLAB_AUTO_MERGE", "")
                           .lower() != "true",
                           max_steps=args.max_steps, ci_timeout=args.ci_timeout))
    except AppAuthError as exc:
        out["error"] = str(exc)
        _emit({**out, "usage": budget.usage_report()})
        return 2
    out["usage"] = budget.usage_report()
    _emit(out)
    return 0 if out.get("stage_at_end") not in (None,) else 2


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
    s = sub.add_parser("serve", help="webhook endpoint feeding the dispatcher")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8080)
    s.add_argument("--peers", choices=("none", "simulated"), default="none",
                   help="none queues events only; simulated uses fake workers")
    s.add_argument("--peers-count", type=int, default=5)
    s.set_defaults(fn=cmd_serve)
    sub.add_parser("recon", help="read-only toolchain scan (safe output)").set_defaults(
        fn=cmd_recon)
    s = sub.add_parser("agent", help="advance the agent-task issue (paid, writes)")
    s.add_argument("--max-steps", type=int, default=30)
    s.add_argument("--ci-timeout", type=int, default=1200)
    s.set_defaults(fn=cmd_agent)
    sub.add_parser("usage", help="usage and estimated cost report").set_defaults(fn=cmd_usage)
    sub.add_parser("provider-limits",
                   help="check provider hard spending limits").set_defaults(fn=cmd_limits)
    for name, fn in (("stop", cmd_stop), ("resume", cmd_resume)):
        s = sub.add_parser(name)
        s.add_argument("--scope", default="global")
        s.add_argument("--reason", default="")
        s.set_defaults(fn=fn)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
