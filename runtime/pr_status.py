"""Pull request status for Quadrahelm QA: one visible state per pull request.

After each QA step, the pull request shows where it stands in four places:

- one ``qa:*`` label, so the pull request list reads at a glance. A label belongs
  to the pull request, not to a commit, so none of them claims that the current
  head passed: ``qa:last-review-passed`` is history. QA's own stop
  is ``qa:needs-human``; the plain ``needs-human`` label is a person's and QA
  never adds or removes it;
- the stage labels of AJ's other repositories beside it (``review:1``,
  ``review:2``, ``cto:final``, ``needs-aj`` and ``built-by-*``), for reading only;
- a commit status named ``Quadrahelm QA`` on the head commit (pending, success or
  failure), so it sits among the checks. Its name carries the pull request's
  number, so it is informational and can't be a required check in a branch rule;
- one status comment, edited in place, with the round, the verdict, the open
  findings, the spend against the limit, CI and the next step.

Everything here is derived from QA's signed records and the step's outcome;
none of it is trusted as input. Publishing is best effort: a refused label or
status never stops QA, and is reported in the context's events.
"""
from __future__ import annotations

from urllib.parse import quote

CONTEXT = "Quadrahelm QA"


def context_for(n: int) -> str:
    """The commit status name for one pull request. GitHub keys a status by
    commit and name, so a per-pull-request name stops two pull requests that
    share a head commit from overwriting each other's verdict."""
    return f"{CONTEXT} (#{int(n)})"
BLOCK = "<!-- quadrahelm-status v1 -->"
HEAD_MARK = "<!-- quadrahelm-status-head {head} human={human} labels={labels} status={status} state={state} -->"

# state: (label, commit status, short description, next step)
STATES = {
    "pending":   ("qa:pending",   "pending", "Waiting for CI before review",
                  "QA reviews this head once CI has finished."),
    "reviewing": ("qa:reviewing", "pending", "Passed review; independent sign-off next",
                  "A third vendor signs off this head."),
    "changes":   ("qa:changes",   "failure", "Changes requested",
                  "A fixer from another vendor works through the checklist, or a person does."),
    "fixing":    ("qa:fixing",    "pending", "A fix was pushed; re-review next",
                  "QA re-reviews the new head once CI has finished."),
    "pass":      ("qa:last-review-passed", "success", "Independent QA passed this head",
                  "A person may merge into staging once CI is green."),
    "human":     ("qa:needs-human", "failure", "A person decides",
                  "A person reviews this pull request; QA makes no further paid request on this head."),
}
# Why QA handed a pull request to a person, in words for the status comment.
REASONS = {
    "no fixer": ("Every vendor that may fix it is used up: the reviewers and sign-off vendors never fix, "
                 "and the fixers that tried gave up. Add a model from another company to "
                 "`LEDGERSLAB_QA_MODELS`, or a person fixes it."),
    "no vendor": ("No vendor is left that neither wrote nor fixed this change, so no independent review is "
                  "possible. Add a model from another company to `LEDGERSLAB_QA_MODELS`, or a person reviews it."),
    "rounds": "The fix rounds ran out without `qa:pass`. A person reads the checklist and decides.",
    "limit": "This pull request's QA spending limit is reached. A person decides whether to spend more.",
}


def reason(result: dict) -> str | None:
    """The person-readable reason behind ``a person decides (...)``, if any."""
    s = str(result.get("status") or "")
    if not s.startswith("a person decides"):
        return None
    key = s[s.find("(") + 1:s.rfind(")")] if "(" in s else ""
    for k, text in REASONS.items():
        if key.startswith(k):
            return text
    return key or None


# Labels QA used before and still clears. ``qa:pass`` read as "the current head
# passed", which no label can promise (R8-F1): only the commit status does.
RETIRED_LABELS = ("qa:pass",)
QA_LABELS = tuple(sorted({*(v[0] for v in STATES.values()), *RETIRED_LABELS}))


# Whose turn it is, in the names AJ's other repositories use. QA owns the three
# stages. ``needs-aj`` is a person's label too, so QA removes only one its own
# status comment says it added.
STAGES = ("review:1", "review:2", "cto:final")
NEEDS_AJ = "needs-aj"
NEEDS_AJ_MARK = "<!-- quadrahelm-status added needs-aj -->"
BUILDERS = {"claude": "claude", "codex": "codex", "cursor": "cursor", "grok": "grok", "gemini": "gemini",
            "agent": "quadrahelm"}


def stage_labels(pr: dict, state: str, reviews: int, have: set, shown: str, head: str) -> tuple[list, list, bool]:
    """(labels to add, labels to remove, whether QA's own needs-aj stands).
    ``shown`` is QA's status comment as it was before this pass."""
    done = reviews or have & {"review:2", "cto:final"}      # a review marked by hand counts
    stage = "cto:final" if state == "pass" else "review:2" if done else "review:1"
    add = [] if stage in have else [stage]
    remove = [s for s in STAGES if s in have and s != stage]
    ours = NEEDS_AJ_MARK in shown
    if state == "human":
        taken_away = ours and NEEDS_AJ not in have and f"<!-- quadrahelm-status-head {head} " in shown
        if NEEDS_AJ not in have and not taken_away:
            add.append(NEEDS_AJ)
            ours = True
    else:
        if ours and NEEDS_AJ in have:
            remove.append(NEEDS_AJ)
        ours = False
    builder = BUILDERS.get(str((pr.get("head") or {}).get("ref") or "").split("/", 1)[0])
    if builder and not any(str(lb).startswith("built-by-") for lb in have):
        add.append(f"built-by-{builder}")
    return add, remove, ours


def classify(result: dict) -> str | None:
    """The state a step's outcome puts the pull request in, or None when the
    outcome says nothing about this head (deferred, error, draft, untrusted)."""
    s = str(result.get("status") or "")
    if s in ("approved", "signed off: qa:pass"):
        return "pass"
    if s == "reviewed: qa:pass":
        return "reviewing" if result.get("signoff") else "pass"
    if s.startswith("waiting for CI before sign-off"):
        return "reviewing"
    if s.startswith("waiting for CI"):
        return "pending"
    if s in ("reviewed: qa:changes", "changes requested", "fix failed", "fix not pushed", "fix error"):
        return "changes"
    if s.startswith("fix pushed"):
        return "fixing"
    if (s in ("waiting for a person", "too large", "signed off: qa:changes")
            or s.startswith("a person decides")):
        return "human"
    return None


def summary(history: list, head: str, limit: float, counted: float) -> dict:
    """Round, last verdict and open findings, from QA's signed records."""
    reviews = [r for r in history if r.get("kind") == "review"]
    here = [r for r in history if r.get("head") == head and r.get("kind") in ("review", "signoff")]
    last = here[-1] if here else None
    # The open checklist is this head's own latest judgment's. A head nobody
    # judged yet carries the latest one on any head: a pushed fix does not
    # resolve it until a review on the new head does.
    judged = [r for r in history if r.get("kind") in ("review", "signoff")]
    latest = last or (judged[-1] if judged else None)
    items = (latest.get("items") or []) if latest and latest.get("verdict") == "changes" else []
    authors = next((r.get("authors") for r in reversed(reviews) if r.get("authors")), None)
    fixers = [f.get("fixer_vendor") for f in history if f.get("kind") == "fix" and f.get("fixer_vendor")]

    def names(vendors):
        out = []
        for v in vendors:
            if v and v not in out:
                out.append(str(v))
        return ", ".join(out) or "–"
    return {"round": len(reviews), "verdict": (last or {}).get("verdict"),
            "open": [i for i in items if isinstance(i, dict)],
            "counted": counted, "limit": limit,
            "roles": {"built": names(authors or ["unknown"]),
                      "reviewed": names(r.get("qa_vendor") for r in reviews),
                      "fixed": names(fixers),
                      "signed": names(r.get("qa_vendor") for r in history if r.get("kind") == "signoff")}}


def _why(result: dict, history: list, head: str) -> str | None:
    """The reason from this step, or from QA's own signed stop record on this
    head (a later pass only says "waiting for a person")."""
    found = reason(result)
    if found:
        return found
    stops = [r for r in history if r.get("head") == head and r.get("kind") == "stop" and r.get("reason")]
    return reason({"status": f"a person decides ({stops[-1]['reason']})"}) if stops else None


def _code(text) -> str:
    """An inline code span that stays inert: QA's comment rules (no mentions,
    HTML, links or table breaks) and no backtick can close the span early."""
    from .qa import safe
    return "`" + safe(text).replace("`", "\u02cb") + "`"


def _block(pr: dict, head: str, state: str, info: dict, ci: str, human: bool,
           why: str | None = None, labels_done: bool = True, status: str = "ok") -> str:
    label, _status, desc, nxt = STATES[state]
    lines = [BLOCK, HEAD_MARK.format(head=head, human="1" if human else "0",
                                    labels="ok" if labels_done else "retry",
                                    status=status, state=state),
             f"### Quadrahelm QA status: `{label}`", "",
             "| | |", "|---|---|",
             f"| Head | `{head[:7]}` |",
             f"| State | {desc} |",
             f"| Round | {info['round'] or '–'} |",
             f"| Last verdict on this head | {('`qa:' + info['verdict'] + '`') if info['verdict'] else 'none yet'} |",
             f"| CI | {ci} |",
             f"| Counted against the QA limit | ${info['counted']:.2f} of ${info['limit']:.2f} |",
             f"| Built by | {info['roles']['built']} |",
             f"| Reviewed by | {info['roles']['reviewed']} |",
             f"| Fixed by | {info['roles']['fixed']} |",
             f"| Signed off by | {info['roles']['signed']} |",
             f"| Next step | {nxt} |"]
    if why:
        lines.insert(lines.index(f"| State | {desc} |") + 1, f"| Why | {why} |")
    if info["open"]:
        lines += ["", "**Open findings**", ""]
        for i in info["open"][:12]:
            from .qa import safe
            line = i.get("line")
            where = (_code(i.get("file")) + (f":{int(line)}" if isinstance(line, int) and not isinstance(line, bool) else "")
                     if i.get("file") else "")
            lines.append(f"- {_code(i.get('id', '?'))} {safe(i.get('severity', ''))} {where}".rstrip())
        if len(info["open"]) > 12:
            lines.append(f"- and {len(info['open']) - 12} more in the latest review")
    lines += ["", "_This comment is kept up to date by Quadrahelm QA and edited in place._"]
    return "\n".join(lines)


def _blocks(gh, n: int, login: str) -> list[dict]:
    """QA's own status comments on this pull request, oldest first."""
    out = []
    for page in range(1, 11):
        batch = gh.get(f"{gh.base}/issues/{n}/comments?per_page=100&page={page}") or []
        out += [c for c in batch
                if (c.get("user") or {}).get("login") == login and BLOCK in str(c.get("body") or "")
                and RETIRED not in str(c.get("body") or "")]
        if len(batch) < 100:
            break
    return out


def _find_block(gh, n: int, login: str) -> dict | None:
    found = _blocks(gh, n, login)
    return found[0] if found else None


RETIRED = "<!-- quadrahelm-status superseded -->"
SUPERSEDED = (f"{BLOCK}\n{RETIRED}\n_Quadrahelm QA status: superseded by the earlier "
              "status comment on this pull request, which is kept up to date._")


def _one_block(ctx, n: int, body: str) -> None:
    """The paid and pending jobs run at the same time, so both can find no
    status comment and post one each. After posting, whoever sees two keeps the
    oldest, brings it up to date and retires the rest: both jobs pick the same
    one, so exactly one is left whatever the order."""
    found = _blocks(ctx.gh, n, ctx.login)
    for extra in found[1:]:
        ctx.gh.write("PATCH", f"/issues/comments/{extra['id']}", {"body": SUPERSEDED})
    if len(found) > 1:
        ctx.gh.write("PATCH", f"/issues/comments/{found[0]['id']}", {"body": body})


def _carried(block: dict | None, head: str) -> str | None:
    """The state the status comment already shows for this very head, for a pass
    that has nothing of its own to say. A pass is never carried: only QA's
    signed record can say that."""
    body = str((block or {}).get("body") or "")
    start = body.find(f"<!-- quadrahelm-status-head {head} ")
    parts = body[start:body.find("-->", start)].split() if start >= 0 else []
    state = next((p[len("state="):] for p in parts if p.startswith("state=")), None)
    return state if state in STATES and state != "pass" else None


def _status_unchanged(gh, head: str, context: str, state: str, desc: str) -> bool:
    """True when the latest commit status for this head and context already
    says exactly this (R6-F4): GitHub keeps at most 1,000 per commit and
    context. A read that fails, or never ends, raises: the caller marks the
    status for a retry."""
    for page in range(1, 11):
        combined = gh.get(f"{gh.base}/commits/{head}/status?per_page=100&page={page}") or {}
        batch = combined.get("statuses") or []
        for st in batch:
            if st.get("context") == context:
                return st.get("state") == state and str(st.get("description") or "") == desc
        if len(batch) < 100:
            return False
    raise RuntimeError("too many commit statuses to read whole")


def can_write_statuses(gh) -> bool:
    """Only a token that was granted commit-status write sets the status; a
    read-only token skips it (labels and the comment still work)."""
    perms = getattr(gh, "permissions", None)
    return perms is None or perms.get("statuses") == "write"


def publish_pending(ctx, pr: dict) -> dict | None:
    """Bring the shown state in line with the live head (no model call): a new
    head is ``qa:pending``; one QA signed a record for (a verdict, a stop, or
    the fix that pushed it) shows that. After writing, the records of the head
    really written (R12-F3) are read again: one that landed meanwhile wins."""
    from . import qa
    n = pr["number"]
    try:
        out = publish(ctx, pr, {"status": "pending pass"})
        if out and out.get("head"):
            try:
                signed = _verdict_on(qa.records(ctx.gh, n, ctx.login, ctx.secret), out["head"])
            except Exception as exc:  # noqa: BLE001  what was written stands (R14-F3)
                ctx.events.append({"pr": n, "status_publish": "records not read again", "error": type(exc).__name__})
                return out
            if signed and classify({"status": signed}) != out["state"]:
                out = publish(ctx, pr, {"status": "pending pass"}) or out
        return out
    except Exception as exc:  # noqa: BLE001
        ctx.events.append({"pr": n, "status_publish": "pending failed", "error": type(exc).__name__})
        return _failed(n)


def _failed(n: int) -> dict:
    """Nothing could be shown: neither unchanged nor published (R8-F6)."""
    return {"pr": n, "state": None, "label": None, "outcome": "failed", "failed": []}


def _verdict_on(history: list, head: str) -> str | None:
    """The step status QA's signed records give this head, if any. A fix counts
    for the commit it pushed, until that commit is reviewed (R8-F4)."""
    here = [r for r in history
            if (r.get("head") == head and r.get("kind") in ("review", "signoff", "stop"))
            or (r.get("kind") == "fix" and r.get("ok") and r.get("pushed") == head)]
    if not here:
        return None
    r = here[-1]
    if r.get("kind") == "fix":
        return "fix pushed"
    if r.get("kind") == "stop":
        return f"a person decides ({r.get('reason') or 'stop'})"
    if r.get("kind") == "signoff":
        return f"signed off: qa:{r.get('verdict')}"
    if r.get("verdict") == "pass":
        return "waiting for CI before sign-off (signed review)" if r.get("needs_signoff") else "approved"
    return "reviewed: qa:changes" if r.get("verdict") == "changes" else None


def _retry_labels(ctx, n: int, pr: dict, head: str, state: str, info: dict, ci: str) -> None:
    try:
        block = _find_block(ctx.gh, n, ctx.login)
        if block and block.get("id"):
            ctx.gh.write("PATCH", f"/issues/comments/{block['id']}",
                         {"body": _block(pr, head, state, info, ci, human=False, labels_done=False)})
    except Exception as exc:  # noqa: BLE001
        ctx.events.append({"pr": n, "status_publish": "retry not recorded", "error": type(exc).__name__})


def _repending(ctx, pr: dict, depth: int):
    """The head moved while publishing: publish the new head as pending, once."""
    if depth >= 2:
        ctx.events.append({"pr": pr["number"], "status_publish": "head kept moving"})
        return _failed(pr["number"])
    return publish(ctx, pr, {"status": "head moved during publication"}, _depth=depth + 1)


def publish(ctx, pr: dict, result: dict, _depth: int = 0) -> dict | None:
    """Make the pull request show the state the step left it in. Best effort.

    Labels, commit status and comment are each compared with what is live and
    written only when they differ (R11-F2, R11-F3): a stale status or CI line is
    put right even when the comment's marker says all was done.

    Returns None when a step with nothing to say found everything in place.
    Otherwise ``outcome`` is ``published`` (all of it is there and the head was
    still the same), ``partial`` (``failed`` names what is not) or ``failed``.

    The pull request is read again first: the step may have pushed a fix or
    the head may have moved, and labels may have changed since the snapshot."""
    from . import qa
    n = pr["number"]
    try:
        live = ctx.gh.get(f"{ctx.gh.base}/pulls/{n}") or pr
        head = (live.get("head") or {}).get("sha") or pr["head"]["sha"]
        blocks = _blocks(ctx.gh, n, ctx.login)
        block = blocks[0] if blocks else None
        state = classify(result)
        # A verdict is about the exact commit it was reached on: the fixer's
        # pushed head for a fix, the evaluated head for everything else. If the
        # live head is anything else, the verdict is discarded, never moved on.
        evaluated = result.get("sha") if state == "fixing" else (result.get("evaluated") or pr["head"]["sha"])
        if state is not None and evaluated != head:
            state = None
        history = qa.records(ctx.gh, n, ctx.login, ctx.secret)
        signed = _verdict_on(history, head)
        if state == "pending" and signed:
            # Waiting for CI says nothing against what QA signed for this very
            # commit: a CI rerun never turns a verdict, a stop or a pushed fix
            # back into pending (R9-F2).
            state = classify({"status": signed}) or state
        neutral, wrote = state is None, False
        if neutral:
            # The live head may already carry a signed verdict (a branch moved
            # back to a reviewed commit, or an earlier label write failed): show
            # that verdict again, never pending over it. Otherwise the state it
            # already shows stands, and a head shown nowhere waits for QA.
            state = (classify({"status": signed}) if signed else None) or _carried(block, head) or "pending"
        info = summary(history, head, ctx.per_pr_usd, qa._counted(history))
        try:
            ci = qa.ci_state(ctx.gh, head)
        except Exception:  # noqa: BLE001
            ci = "unknown"
        # The reads above take time: a push in between would let a verdict land
        # on a head that was never reviewed. Read the head again right before
        # changing anything, and start over (as pending) if it moved.
        fresh = ctx.gh.get(f"{ctx.gh.base}/pulls/{n}") or live
        if ((fresh.get("head") or {}).get("sha") or head) != head:
            return _repending(ctx, pr, _depth)
        if (fresh.get("state") != "open" or fresh.get("draft")
                or (fresh.get("base") or {}).get("ref") != (pr.get("base") or {}).get("ref")):
            # Closed, made a draft or retargeted since it was selected (R13-F3).
            ctx.events.append({"pr": n, "status_publish": "no longer eligible: nothing written"})
            return None
        live = fresh
        want = STATES[state][0]
        have = {(lb or {}).get("name") for lb in live.get("labels") or []}
        failed = []
        add, remove, needs_aj = stage_labels(live, state, info["round"], have, str((block or {}).get("body") or ""), head)
        try:
            for lb in [lb for lb in QA_LABELS if lb in have and lb != want] + remove:
                wrote = True
                ctx.gh.write("DELETE", f"/issues/{n}/labels/{quote(lb, safe='')}", {})
            add = ([] if want in have else [want]) + add
            if add:
                wrote = True
                ctx.gh.write("POST", f"/issues/{n}/labels", {"labels": add})
        except Exception as exc:  # noqa: BLE001
            failed.append(("labels", type(exc).__name__))
        if can_write_statuses(ctx.gh):
            try:
                _label, status, desc, _nxt = STATES[state]
                if not _status_unchanged(ctx.gh, head, context_for(n), status, desc[:140]):
                    wrote = True
                    ctx.gh.write("POST", f"/statuses/{head}", {"state": status, "context": context_for(n),
                                                              "description": desc[:140]})
            except Exception as exc:  # noqa: BLE001
                failed.append(("status", type(exc).__name__))
        try:
            body = _block(live, head, state, info, ci, human=state == "human",
                          why=_why(result, history, head) if state == "human" else None,
                          labels_done=not any(w == "labels" for w, _ in failed),
                          status="retry" if any(w == "status" for w, _ in failed)
                          else "ok" if can_write_statuses(ctx.gh) else "skipped")
            if needs_aj:
                body += f"\n{NEEDS_AJ_MARK}"
            same = len(blocks) == 1 and str(block.get("body") or "").replace("\r", "").strip() == body.strip()
            if not same:
                wrote = True
                if block and block.get("id"):
                    ctx.gh.write("PATCH", f"/issues/comments/{block['id']}", {"body": body})
                else:
                    ctx.gh.write("POST", f"/issues/{n}/comments", {"body": body})
                _one_block(ctx, n, body)
        except Exception as exc:  # noqa: BLE001
            failed.append(("comment", type(exc).__name__))
        for what, err in failed:
            ctx.events.append({"pr": n, "status_publish": f"{what} failed", "error": err})
        # Whatever failed above, the head is checked again: a push during
        # publication means the label just written belongs to the old head, so
        # the new head is shown as pending (the SHA-bound record stays the authority).
        try:
            after = ctx.gh.get(f"{ctx.gh.base}/pulls/{n}") or live
            moved = ((after.get("head") or {}).get("sha") or head) != head
        except Exception as exc:  # noqa: BLE001
            ctx.events.append({"pr": n, "status_publish": "head check failed", "error": type(exc).__name__})
            moved = None
        if moved is not False and want == STATES["pass"][0]:
            # The label only says the last review passed; the SHA-bound commit
            # status is the authority (R6-F1, R8-F1). If the head moved, or could
            # not be read again, the label is still taken back.
            try:
                for lb in (want, "cto:final"):
                    ctx.gh.write("DELETE", f"/issues/{n}/labels/{quote(lb, safe='')}", {})
            except Exception as exc:  # noqa: BLE001
                ctx.events.append({"pr": n, "status_publish": "pass label kept", "error": type(exc).__name__})
            # Whether or not that worked, the comment says the labels are not
            # done, so the next pass puts them right (R7-F2).
            _retry_labels(ctx, n, live, head, state, info, ci)
        if moved:
            return _repending(ctx, pr, _depth)
        if neutral and not wrote and not failed and moved is False:
            return None
        missing = [what for what, _err in failed] + (["head check"] if moved is None else [])
        parts = {"labels", "comment", *(["status"] if can_write_statuses(ctx.gh) else [])}
        outcome = "published" if not missing else "partial" if parts - set(missing) else "failed"
        return {"pr": n, "head": head, "state": state, "label": want, "outcome": outcome, "failed": missing}
    except Exception as exc:  # noqa: BLE001  status is a view; QA itself never fails on it
        ctx.events.append({"pr": n, "status_publish": "failed", "error": type(exc).__name__})
        return _failed(n)
