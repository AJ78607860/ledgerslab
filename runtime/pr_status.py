"""Pull request status for Quadrahelm QA: one visible state per pull request.

After each QA step, the pull request shows where it stands in three places:

- one ``qa:*`` label (or ``needs-human``), so the pull request list reads at a glance;
- a commit status named ``Quadrahelm QA`` on the head commit (pending, success or
  failure), so it sits among the checks and can be made a required check;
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
HEAD_MARK = "<!-- quadrahelm-status-head {head} human={human} -->"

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
    "pass":      ("qa:pass",      "success", "Independent QA passed this head",
                  "A person may merge into staging once CI is green."),
    "human":     ("needs-human",  "failure", "A person decides",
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


QA_LABELS = tuple(sorted({v[0] for k, v in STATES.items() if k != "human"}))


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
    items = (last.get("items") or []) if last and last.get("verdict") == "changes" else []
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
           why: str | None = None) -> str:
    label, _status, desc, nxt = STATES[state]
    lines = [BLOCK, HEAD_MARK.format(head=head, human="1" if human else "0"),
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


def _find_block(gh, n: int, login: str) -> dict | None:
    page = 1
    while page <= 10:
        batch = gh.get(f"{gh.base}/issues/{n}/comments?per_page=100&page={page}") or []
        for c in batch:
            if (c.get("user") or {}).get("login") == login and BLOCK in str(c.get("body") or ""):
                return c
        if len(batch) < 100:
            return None
        page += 1
    return None


def _block_head(block: dict | None) -> tuple[str | None, bool]:
    body = str((block or {}).get("body") or "")
    start = body.find("<!-- quadrahelm-status-head ")
    if start < 0:
        return None, False
    parts = body[start:].split(" ", 3)
    return (parts[2] if len(parts) > 2 else None), "human=1" in body[start:start + 120]


def _qa_applied_needs_human(gh, n: int, login: str) -> bool:
    """True only when the latest application of needs-human on this pull
    request was QA's own. Unreadable history fails closed (False)."""
    try:
        events = []
        page = 1
        while page <= 10:
            batch = gh.get(f"{gh.base}/issues/{n}/events?per_page=100&page={page}") or []
            events.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        else:
            return False
    except Exception:  # noqa: BLE001
        return False
    applied = [e for e in events if e.get("event") == "labeled"
               and (e.get("label") or {}).get("name") == "needs-human"]
    return bool(applied) and (applied[-1].get("actor") or {}).get("login") == login


def _repending(ctx, pr: dict, depth: int):
    """The head moved while publishing: publish the new head as pending, once."""
    if depth >= 2:
        ctx.events.append({"pr": pr["number"], "status_publish": "head kept moving"})
        return None
    return publish(ctx, pr, {"status": "head moved during publication"}, _depth=depth + 1)


def publish(ctx, pr: dict, result: dict, _depth: int = 0) -> dict | None:
    """Make the pull request show the state the step left it in. Best effort.

    The pull request is read again first: the step may have pushed a fix or
    the head may have moved, and labels may have changed since the snapshot."""
    from . import qa
    n = pr["number"]
    try:
        live = ctx.gh.get(f"{ctx.gh.base}/pulls/{n}") or pr
        head = (live.get("head") or {}).get("sha") or pr["head"]["sha"]
        block = _find_block(ctx.gh, n, ctx.login)
        old_head, old_human = _block_head(block)
        state = classify(result)
        # A verdict is about the exact commit it was reached on: the fixer's
        # pushed head for a fix, the evaluated head for everything else. If the
        # live head is anything else, the verdict is discarded, never moved on.
        evaluated = result.get("sha") if state == "fixing" else (result.get("evaluated") or pr["head"]["sha"])
        if state is not None and evaluated != head:
            state = None
        if state is None:
            if old_head == head:
                return None                    # nothing new to say about this head
            # No status yet, or new commits: this head waits for QA. QA is the
            # only writer of these labels and the status, so nothing races it.
            state = "pending"
        history = qa.records(ctx.gh, n, ctx.login, ctx.secret)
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
        live = fresh
        want = STATES[state][0]
        have = {(lb or {}).get("name") for lb in live.get("labels") or []}
        for lb in QA_LABELS:
            if lb in have and lb != want:
                ctx.gh.write("DELETE", f"/issues/{n}/labels/{quote(lb, safe='')}", {})
        # needs-human is cleared only when QA itself set it for an older head,
        # and only if QA made the latest application: a person's hold stays.
        if ("needs-human" in have and want != "needs-human" and old_human and old_head not in (None, head)
                and _qa_applied_needs_human(ctx.gh, n, ctx.login)):
            ctx.gh.write("DELETE", f"/issues/{n}/labels/needs-human", {})
        added = False
        if want not in have:
            ctx.gh.write("POST", f"/issues/{n}/labels", {"labels": [want]})
            added = True
        # QA owns needs-human when it added the label itself, or when the label
        # it set before is still in place and QA made its latest application.
        # Ownership carries across heads, so a later pass can clear QA's stop.
        owns = state == "human" and (added or (old_human and "needs-human" in have
                                               and (old_head == head or _qa_applied_needs_human(ctx.gh, n, ctx.login))))
        body = _block(live, head, state, info, ci, human=owns,
                      why=_why(result, history, head) if state == "human" else None)
        if block and block.get("id"):
            ctx.gh.write("PATCH", f"/issues/comments/{block['id']}", {"body": body})
        else:
            ctx.gh.write("POST", f"/issues/{n}/comments", {"body": body})
        _label, status, desc, _nxt = STATES[state]
        ctx.gh.write("POST", f"/statuses/{head}", {"state": status, "context": context_for(n),
                                                  "description": desc[:140]})
        # A push during publication: the label just written belongs to the old
        # head. Show the new head as pending instead (the SHA-bound record stays
        # the authority either way).
        after = ctx.gh.get(f"{ctx.gh.base}/pulls/{n}") or live
        if ((after.get("head") or {}).get("sha") or head) != head:
            return _repending(ctx, pr, _depth)
        return {"pr": n, "state": state, "label": want}
    except Exception as exc:  # noqa: BLE001  status is a view; QA itself never fails on it
        ctx.events.append({"pr": n, "status_publish": "failed", "error": type(exc).__name__})
        return None
