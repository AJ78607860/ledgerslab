"""One free pass over every setting the paid paths need, before anything runs.

Four one-after-another configuration trips activated the Caliber pilot on
25 Dec 2026: a missing ``weekly_usd``, a suspended Layer, an unstated budget
share and an OpenRouter key flag. Each run surfaced exactly one of them. This
command reads every setting the ``qa`` and dispatch commands will need and
reports EVERYTHING missing or wrong in one go (AJ, issue #276). It is free:
no model call, no write, no token spent beyond read-only GitHub and metadata
requests.

Unknown is not zero: a check that cannot run because an earlier one failed is
reported as not checked, never as passing.
"""
from __future__ import annotations

import json
from types import SimpleNamespace


def _check(out: list, name: str, fn) -> bool:
    """Run one check; a problem is recorded, never raised. True when clean."""
    try:
        fn()
        return True
    except Exception as exc:  # noqa: BLE001  every problem is listed, none stops the pass
        out.append(f"{name}: {type(exc).__name__}: {str(exc)[:200]}" if str(exc)
                   else f"{name}: {type(exc).__name__}")
        return False


def _openrouter_key(env, out: list, share) -> None:
    """The agents' key: label, reachable metadata, and a limit that bounds the
    week inside their share (the same rules the paid path enforces)."""
    from .__main__ import agents_week_ceiling
    from .pilot_spend import masked_key_matches, urllib_transport
    key = (env.get("LEDGERSLAB_PILOT_OPENROUTER_KEY") or "").strip()
    label = (env.get("LEDGERSLAB_PILOT_KEY_LABEL") or "").strip()
    if not key:
        if share:
            out.append("openrouter: agents_weekly_usd is stated but LEDGERSLAB_PILOT_OPENROUTER_KEY is not set")
        return
    if not label:
        out.append("openrouter: the key needs LEDGERSLAB_PILOT_KEY_LABEL, its exact label")
        return
    status, body = urllib_transport("GET", "https://openrouter.ai/api/v1/key",
                                    {"Authorization": f"Bearer {key}"}, None, 30)
    if status != 200:
        out.append(f"openrouter: GET /api/v1/key returned HTTP {status}")
        return
    try:
        data = json.loads(body)["data"]
    except (KeyError, TypeError, ValueError):
        out.append("openrouter: key metadata is not readable")
        return
    if not isinstance(data, dict) or (label not in (data.get("label"), data.get("name"))
                                      and not masked_key_matches(data.get("label"), key)):
        out.append("openrouter: the key does not match LEDGERSLAB_PILOT_KEY_LABEL")
        return
    if not _check(out, "openrouter", lambda: agents_week_ceiling(data)):
        return
    if share is not None and agents_week_ceiling(data) > share:
        out.append("openrouter: the key limit is above agents_weekly_usd, the agents' share")


def _layer(env, out: list) -> None:
    """The AJ LLM Layer: configured, well-formed and answering. Any HTTP answer
    below 500 counts as up (401 is the Layer awake and asking for its key)."""
    from .pilot_spend import urllib_transport
    from .qa_repos import layer_providers
    _check(out, "layer", lambda: layer_providers(env, SimpleNamespace(prices={}), "non_personal"))
    url = (env.get("AJ_LLM_LAYER_URL") or "").strip().rstrip("/")
    if not url:
        return                   # layer_providers has already said the URL is missing
    if not (env.get("AJ_LLM_LAYER_KEY") or "").strip():
        out.append("layer: AJ_LLM_LAYER_KEY is not set")
    def ping():
        status, _ = urllib_transport("GET", url + "/", {}, None, 30)
        if status >= 500 or status == 0:
            raise ValueError(f"HTTP {status}: the Layer looks down or suspended")
    _check(out, "layer", ping)


def _qa_app(env, out: list) -> None:
    """The review App for other repositories: every variable, the installation
    and its exact permissions, per the configured target list."""
    from . import qa_repos
    if not (env.get("LEDGERSLAB_QA_REPOS") or "").strip():
        return
    if qa_repos.provider_mode(env) != "ajllm":
        out.append("qa-app: other repositories are reviewed only with LEDGERSLAB_QA_PROVIDER=ajllm")
    try:
        targets = qa_repos.parse_targets(env.get("LEDGERSLAB_QA_REPOS", ""), env.get("LEDGERSLAB_REPOSITORY"))
    except Exception as exc:  # noqa: BLE001
        out.append(f"qa-app: LEDGERSLAB_QA_REPOS: {str(exc)[:200]}")
        return
    for name in ("LEDGERSLAB_QA_APP_ID", "LEDGERSLAB_QA_APP_PRIVATE_KEY", "LEDGERSLAB_QA_INSTALLATION_ID"):
        if not (env.get(name) or "").strip():
            out.append(f"qa-app: {name} is not set")
    def verify():
        app, installation = qa_repos.review_app(env)
        qa_repos.verify_qa_installation(app, installation, targets)
    _check(out, "qa-app", verify)


def problems(env) -> list[str]:
    """Every problem the paid paths would trip on, in one list."""
    from .autonomous import settings
    out: list[str] = []
    resolved = None
    def load():
        nonlocal resolved
        resolved = settings(env)
    _check(out, "settings", load)
    share = (resolved or {}).get("agents_weekly_usd")
    weekly = (resolved or {}).get("weekly_usd")
    repos = (env.get("LEDGERSLAB_QA_REPOS") or "").strip()
    if resolved is not None and repos and qa_mode(env) == "ajllm":
        if weekly is None:
            out.append("settings: weekly_usd is not stated (LEDGERSLAB or LEDGERSLAB_PILOT_BUDGET)")
        if share is None:
            out.append("settings: QA on the AJ LLM Layer needs agents_weekly_usd in LEDGERSLAB, "
                       "the agents' fixed share of the weekly budget")
    _check(out, "openrouter", lambda: _openrouter_key(env, out, share))
    if qa_mode(env) == "ajllm":
        _layer(env, out)
    _qa_app(env, out)
    return out


def qa_mode(env) -> str:
    from .qa_repos import provider_mode
    return provider_mode(env)
