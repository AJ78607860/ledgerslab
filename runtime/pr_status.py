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
             f"| QA spend | ${info['counted']:.2f} of ${info['limit']:.2f} |",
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
            where = f"`{i.get('file')}`" + (f":{i.get('line')}" if i.get("line") else "") if i.get("file") else ""
            lines.append(f"- `{i.get('id', '?')}` {i.get('severity', '')} {where}".rstrip())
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


def publish(ctx, pr: dict, result: dict) -> dict | None:
    """Make the pull request show the state the step left it in. Best effort."""
    from . import qa
    n, head = pr["number"], pr["head"]["sha"]
    try:
        block = _find_block(ctx.gh, n, ctx.login)
        old_head, old_human = _block_head(block)
        state = classify(result)
        if state is None:
            if old_head in (None, head):
                return None                    # nothing new to say about this head
            state = "pending"                  # new commits: the old state no longer applies
        history = qa.records(ctx.gh, n, ctx.login, ctx.secret)
        info = summary(history, head, ctx.per_pr_usd, qa._counted(history))
        try:
            ci = qa.ci_state(ctx.gh, head)
        except Exception:  # noqa: BLE001
            ci = "unknown"
        want = STATES[state][0]
        have = {(lb or {}).get("name") for lb in pr.get("labels") or []}
        for lb in QA_LABELS:
            if lb in have and lb != want:
                ctx.gh.write("DELETE", f"/issues/{n}/labels/{quote(lb, safe='')}", {})
        # needs-human is cleared only when QA itself set it for an older head:
        # a person's own needs-human stays until a person removes it.
        if "needs-human" in have and want != "needs-human" and old_human and old_head not in (None, head):
            ctx.gh.write("DELETE", f"/issues/{n}/labels/needs-human", {})
        if want not in have:
            ctx.gh.write("POST", f"/issues/{n}/labels", {"labels": [want]})
        body = _block(pr, head, state, info, ci, human=state == "human" or (old_human and old_head == head),
                      why=_why(result, history, head) if state == "human" else None)
        if block and block.get("id"):
            ctx.gh.write("PATCH", f"/issues/comments/{block['id']}", {"body": body})
        else:
            ctx.gh.write("POST", f"/issues/{n}/comments", {"body": body})
        _label, status, desc, _nxt = STATES[state]
        ctx.gh.write("POST", f"/statuses/{head}", {"state": status, "context": CONTEXT,
                                                  "description": desc[:140]})
        return {"pr": n, "state": state, "label": want}
    except Exception as exc:  # noqa: BLE001  status is a view; QA itself never fails on it
        ctx.events.append({"pr": n, "status_publish": "failed", "error": type(exc).__name__})
        return None
