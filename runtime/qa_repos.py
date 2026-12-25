"""Quadrahelm QA on the AJ LLM Layer, for every repository AJ lists.

AJ, 23 Dec 2026: Quadrahelm QA reviews pull requests across his whole GitHub
(Ledger's Lab, Caliber, AJ Assistant and the rest), and the private
repositories' code goes to models only through his own LLM Layer, never
through OpenRouter.

What this adds to ``runtime/qa.py`` (docs/qa.md, "AJ LLM Layer and other
repositories"):

- ``LEDGERSLAB_QA_PROVIDER=ajllm``: QA asks the AJ LLM Layer
  (``AJ_LLM_LAYER_URL``, ``AJ_LLM_LAYER_KEY``) instead of OpenRouter. There is
  one reviewer per vendor in ``LEDGERSLAB_QA_VENDORS`` (default
  ``openai,anthropic``), each pinned to that vendor: the Layer is asked to
  narrow to it, and an answer from any other vendor is refused, so a reviewer
  is still never the change's author. The OpenRouter path is not changed.
- ``LEDGERSLAB_QA_REPOS``: other repositories, ``owner/name[:base[:check]]``
  separated by commas. Each is reviewed through a separate GitHub App
  installation (``LEDGERSLAB_QA_APP_ID``, ``LEDGERSLAB_QA_APP_PRIVATE_KEY``,
  ``LEDGERSLAB_QA_INSTALLATION_ID``) that sees exactly those repositories and
  may only read and comment. Review and comment only: no fixes are pushed,
  nothing is merged, and nothing is written to Ledger's Lab's shared memory.
  Their code is personal data to the Layer, and it is refused outright
  unless the provider is the Layer (``qa.private_route``).
- ``LEDGERSLAB_QA_REPO_USD``: the most one pass may spend on one repository.
"""
from __future__ import annotations

import time

import math
import os
import re
from dataclasses import dataclass

from .github_app import AppAuthError, GitHubApp, WriteClient, select_installation
from .providers import AJLayerProvider

# Ledger's Lab under its old and its current owner; GitHub redirects the old name.
LEDGERSLAB_REPOS = frozenset({"aj78607860/ledgerslab", "ledgerslabai/ledgerslab"})
MAX_REPOS = 20
DEFAULT_VENDORS = ("openai", "anthropic")
DEFAULT_REPO_USD = 6.0
QA_PURPOSE = "quadrahelm_qa"
_REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
_BASE = re.compile(r"[A-Za-z0-9._/-]{1,100}")
_CHECK = re.compile(r"[A-Za-z0-9 _.()/-]{1,100}")
_VENDOR = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_APP = re.compile(r"[a-z0-9][a-z0-9-]{0,99}")
_LEVEL = {"none": 0, "read": 1, "write": 2, "admin": 3}
# Everything the review App may hold, at most at these levels. It reads the
# pull request, its files and its checks, and comments on it. Nothing else.
# Exactly the documented App setup: an installation granting anything more,
# such as Actions or commit statuses, is refused (QA on #247, R2-F4).
QA_SCOPES = {"metadata": "read", "contents": "read", "pull_requests": "write", "issues": "write",
             "checks": "read"}
# GitHub judges a comment on a pull request by the pull_requests permission,
# in practice whatever the token's issues level says, so commenting needs
# pull_requests:write (both pilot runs of 25 Dec 2026 were refused with 403
# until it was granted). The runtime still allows nothing but comments: the
# ReviewClient's allow-list has one endpoint, and review events other than
# COMMENT are refused before the request is sent.
QA_REQUIRED = {"contents": "read", "pull_requests": "write", "issues": "write", "checks": "read"}


@dataclass(frozen=True)
class Target:
    repo: str                  # owner/name
    base: str | None = None    # None: the repository's default branch
    check: str = "tests"
    app: str = "github-actions"  # the App (its slug) that publishes the check


def provider_mode(env) -> str:
    """``openrouter`` (as before) or ``ajllm``. Anything else is refused."""
    mode = (env.get("LEDGERSLAB_QA_PROVIDER") or "openrouter").strip().lower()
    if mode not in ("openrouter", "ajllm"):
        raise ValueError("LEDGERSLAB_QA_PROVIDER must be openrouter or ajllm")
    if mode == "ajllm" and not ((env.get("AJ_LLM_LAYER_URL") or "").strip()
                                and (env.get("AJ_LLM_LAYER_KEY") or "").strip()):
        raise ValueError("QA on the AJ LLM Layer needs AJ_LLM_LAYER_URL and AJ_LLM_LAYER_KEY")
    return mode


def layer_providers(env, budget, data_class: str, transport=None) -> list:
    """One reviewer per vendor, each pinned to it, on the AJ LLM Layer."""
    raw = (env.get("LEDGERSLAB_QA_VENDORS") or ",".join(DEFAULT_VENDORS))
    from .providers import AJLayerProvider
    # One spelling per vendor (xai = x-ai) before the duplicate check (QA on #247, R1-F4).
    vendors = [AJLayerProvider.canonical(v.strip().lower()) for v in raw.split(",") if v.strip()]
    if len(vendors) < 2 or len(set(vendors)) != len(vendors) or not all(_VENDOR.fullmatch(v) for v in vendors):
        raise ValueError("LEDGERSLAB_QA_VENDORS: at least two distinct vendor names, such as openai,anthropic")
    tier = (env.get("LEDGERSLAB_QA_TIER") or "standard").strip().lower()
    # The QA command builds its budget without prices (the OpenRouter path loads
    # live ones). The Layer's tiers have their own reserve prices: without them a
    # weekly limit refuses every Layer call before it is sent (QA on #247, R2-F1).
    from .budget import DEFAULT_PRICES
    for key, price in DEFAULT_PRICES.items():
        if key[0] == AJLayerProvider.name:
            budget.prices.setdefault(key, price)
    kw = {"api_key": (env.get("AJ_LLM_LAYER_KEY") or "").strip()}
    if transport is not None:
        kw["transport"] = transport
    return [AJLayerProvider(env.get("AJ_LLM_LAYER_URL", ""), budget, tier=tier, data_class=data_class,
                            purpose=QA_PURPOSE, pin=v, **kw) for v in vendors]


def parse_targets(raw: str, primary_repo: str | None = None) -> list[Target]:
    """``owner/name[:base[:check[:app]]]`` entries, comma-separated. ``app`` is
    the slug of the App that publishes the check, GitHub Actions by default
    (QA on #247, R2-F5). Ledger's Lab itself is refused here, under its known
    names and the configured one (``primary_repo``, else ``LEDGERSLAB_REPOSITORY``):
    its own pass already reviews it (R6-F3)."""
    primary = (primary_repo or os.environ.get("LEDGERSLAB_REPOSITORY") or "").strip().lower()
    out, seen = [], set()
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        parts = entry.split(":")
        if len(parts) > 4 or not _REPO.fullmatch(parts[0]) or ".." in parts[0]:
            raise ValueError("LEDGERSLAB_QA_REPOS: each entry is owner/name[:base[:check[:app]]]")
        repo = parts[0]
        base = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
        check = parts[2].strip() if len(parts) > 2 and parts[2].strip() else "tests"
        app = parts[3].strip().lower() if len(parts) > 3 and parts[3].strip() else "github-actions"
        if not _APP.fullmatch(app):
            raise ValueError("LEDGERSLAB_QA_REPOS: a check App must be an App slug such as github-actions")
        if (base is not None and (not _BASE.fullmatch(base) or ".." in base)) or not _CHECK.fullmatch(check):
            raise ValueError("LEDGERSLAB_QA_REPOS: a base branch or check name is not valid")
        if repo.lower() in LEDGERSLAB_REPOS or repo.lower() == primary:
            raise ValueError("LEDGERSLAB_QA_REPOS: Ledger's Lab is already reviewed by its own pass")
        if repo.lower() in seen:
            raise ValueError("LEDGERSLAB_QA_REPOS: a repository is listed twice")
        seen.add(repo.lower())
        out.append(Target(repo, base, check, app))
    if len(out) > MAX_REPOS:
        raise ValueError(f"LEDGERSLAB_QA_REPOS: at most {MAX_REPOS} repositories")
    return out


def max_prs(repo_usd: float, per_pr_usd: float) -> int:
    """Pull requests one pass may take a step, so that a pass never spends
    more than ``repo_usd`` on one repository (each is held to ``per_pr_usd``)."""
    if not (math.isfinite(repo_usd) and repo_usd >= 0 and per_pr_usd > 0):
        raise ValueError("LEDGERSLAB_QA_REPO_USD must be a dollar amount of 0 or more")
    return int(repo_usd // per_pr_usd)


def _within(granted: dict, allowed: dict) -> bool:
    return all(k in allowed and _LEVEL.get(v, 9) <= _LEVEL[allowed[k]] for k, v in granted.items())


def verify_qa_installation(app, installation: dict, targets: list[Target]) -> None:
    """The review App: selected repositories only, exactly the listed ones,
    and no permission beyond reading and commenting."""
    if installation.get("repository_selection") != "selected":
        raise AppAuthError("the QA App must be installed on selected repositories")
    granted = installation.get("permissions") or {}
    if not _within(granted, QA_SCOPES):
        raise AppAuthError("the QA App may only read and comment (permissions exceed the QA scope)")
    if any(_LEVEL.get(granted.get(k, "none"), 0) < _LEVEL[v] for k, v in QA_REQUIRED.items()):
        raise AppAuthError("the QA App needs read contents and checks, and write pull requests and issues")
    names = {r.get("full_name", "").lower() for r in app.installation_repositories(installation)}
    if names != {t.repo.lower() for t in targets}:
        raise AppAuthError("the QA App installation must see exactly the repositories in LEDGERSLAB_QA_REPOS")


class ReviewClient(WriteClient):
    """One repository; may read, and may only add comments. No merges, no pushes.

    Comments are sent with a separate token holding issues:write alone. GitHub
    judges a comment on a pull request by the pull_requests permission whenever
    the token carries one, so the read token (pull_requests:read) is refused
    with HTTP 403 even though issues:write would have been accepted on its own
    (found activating the Caliber pilot, 25 Dec 2026)."""
    ALLOWED = (("POST", re.compile(r"^/issues/\d+/comments$")),)
    merge_base = None

    def __init__(self, token, permissions, transport, repo_full, comment_token: str = ""):
        super().__init__(token, permissions, transport, repo_full)
        self._comment_token = comment_token or token

    def _write_token(self) -> str:
        return self._comment_token

    def secret_values(self) -> list:
        import base64 as _b64
        return super().secret_values() + [
            self._comment_token,
            _b64.b64encode(f"x-access-token:{self._comment_token}".encode()).decode()]

    def __repr__(self):
        return "ReviewClient(<redacted>)"


# The comments-only token: issues:write and the metadata GitHub always adds.
COMMENT_SCOPES = {"issues": "write", "pull_requests": "write", "metadata": "read"}


def review_client(app, installation: dict, repo: str) -> ReviewClient:
    granted = installation.get("permissions") or {}
    wanted = {k: QA_SCOPES[k] for k in granted if k in QA_SCOPES}
    name = [repo.split("/", 1)[1]]
    resp = app._call("POST", f"/app/installations/{int(installation['id'])}/access_tokens",
                     app._jwt(), body={"permissions": wanted, "repositories": name})
    if not _within(resp.get("permissions") or {}, QA_SCOPES):
        raise AppAuthError("the QA token carries more than read and comment permissions")
    repos = resp.get("repositories")
    if repos is None or [r.get("full_name", "").lower() for r in repos] != [repo.lower()]:
        raise AppAuthError("the QA token is not restricted to the target repository")
    say = app._call("POST", f"/app/installations/{int(installation['id'])}/access_tokens",
                    app._jwt(), body={"permissions": {"issues": "write", "pull_requests": "write"}, "repositories": name})
    if not _within(say.get("permissions") or {}, COMMENT_SCOPES):
        raise AppAuthError("the QA comment token carries more than commenting permissions")
    say_repos = say.get("repositories")
    if say_repos is None or [r.get("full_name", "").lower() for r in say_repos] != [repo.lower()]:
        raise AppAuthError("the QA comment token is not restricted to the target repository")
    return ReviewClient(resp["token"], resp.get("permissions") or {}, app.transport, repo,
                        comment_token=say["token"])


def review_app(env) -> tuple[GitHubApp, dict]:
    app = GitHubApp(env.get("LEDGERSLAB_QA_APP_ID", ""), env.get("LEDGERSLAB_QA_APP_PRIVATE_KEY", ""))
    if not (env.get("LEDGERSLAB_QA_INSTALLATION_ID") or "").strip():
        raise AppAuthError("LEDGERSLAB_QA_INSTALLATION_ID is required for other repositories")
    return app, select_installation(app, env.get("LEDGERSLAB_QA_INSTALLATION_ID"))


def week_elsewhere(env, secret: bytes, *, app=None, installation=None, now=None, since=None,
                   route=None) -> dict:
    """Every configured repository's signed QA spend this week, by repository.
    ``route``: only what went through that provider. Fails closed: a repository
    whose week cannot be read whole raises ValueError."""
    from . import qa
    targets = parse_targets(env.get("LEDGERSLAB_QA_REPOS", ""), env.get("LEDGERSLAB_REPOSITORY"))
    if not targets:
        return {}
    kw = {} if route is None else {"route": route}
    try:
        if app is None or installation is None:
            app, installation = review_app(env)
        verify_qa_installation(app, installation, targets)
        login = app.app()["slug"] + "[bot]"
        at = time.time() if now is None else now
        return {t.repo: qa.weekly_spent(review_client(app, installation, t.repo), login, secret, at, since, **kw)
                for t in targets}
    except (AppAuthError, qa.QAError, KeyError, TypeError) as exc:
        raise ValueError(f"the other repositories' weekly QA spend could not be read: {exc}") from None


def carry_others(env, budget, secret: bytes, *, app=None, installation=None, now=None,
                 since=None) -> float:
    """Every configured repository's signed QA spend this week, carried into
    the budget before ANY paid QA call, whatever this run reviews (QA on #247,
    R4-F1): the accounting scope is all of AJ's repositories even when only
    Ledger's Lab is reviewed. Nothing is carried unless every one was read."""
    since = getattr(budget, "week_start", None) if since is None else since
    spent = week_elsewhere(env, secret, app=app, installation=installation, now=now, since=since)
    for repo, usd in spent.items():
        budget.carry(usd, f"qa:{repo.lower()}")
    return round(sum(spent.values()), 4)


def run_others(env, *, budget, trusted: set, secret: bytes, per_pr_usd: float, stopped, gate,
               app=None, installation=None, redact=None, transport=None, now=None) -> dict:
    """One QA pass over every repository in ``LEDGERSLAB_QA_REPOS``. Each
    repository's result is reported on its own; one failure never stops the rest.
    Their weekly spend was carried before the run began (``carry_others``)."""
    from . import qa
    targets = parse_targets(env.get("LEDGERSLAB_QA_REPOS", ""), env.get("LEDGERSLAB_REPOSITORY"))
    if not targets:
        return {}
    if provider_mode(env) != "ajllm":
        # Refused, never degraded: private code does not go through OpenRouter.
        raise ValueError("other repositories are reviewed only with LEDGERSLAB_QA_PROVIDER=ajllm")
    limit = max_prs(float(env.get("LEDGERSLAB_QA_REPO_USD") or DEFAULT_REPO_USD), per_pr_usd)
    if app is None or installation is None:
        app, installation = review_app(env)
    verify_qa_installation(app, installation, targets)
    login = app.app()["slug"] + "[bot]"
    out = {}
    for t in targets:
        if stopped and stopped():
            out[t.repo] = [{"status": "stopped"}]
            break
        try:
            gh = review_client(app, installation, t.repo)
            if redact is not None:
                redact(gh.secret_values())
            base = t.base or gh.get(gh.base).get("default_branch") or "main"
            ctx = qa.Context(gh, login, secret, layer_providers(env, budget, "personal", transport),
                             trusted, stopped=stopped, gate=gate, per_pr_usd=per_pr_usd,
                             required_check=t.check, check_app=t.app, private=True, max_prs=limit)
            out[t.repo] = qa.run(ctx, base=base)
        except Exception as exc:  # noqa: BLE001  one repository never stops the others
            out[t.repo] = [{"status": "error", "error": type(exc).__name__, "detail": str(exc)[:160]}]
    return out
