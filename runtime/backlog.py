"""Generic eligibility for a repository that runs a staged pull-request review
flow (for example ``review:1`` → ``review:2`` → ``<who>:final``).

Ledger's Lab joins such a repository as one more independent peer. It reads
the same labels and step comments the existing peers use, so it never
duplicates or contradicts their claims, and it follows the repository's own
priority: final-stage reviews first, then first-stage reviews, then new
builds. Everything is derived from the ``RepoProfile``; there is no
repository-specific code here.

Comments are untrusted. Only the structured step line that the repository's
own instructions define (``**<peer>, step: <step>**``) and Ledger's Lab's own
signed markers are read, and only to *exclude* work (independence), never to
authorise it.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from .repo_profile import RepoProfile

STEP_LINE = re.compile(r"\*\*\s*([A-Za-z0-9_-]{1,40})(?:\s*\([^)\n]{0,40}\))?\s*,\s*step\s*:\s*"
                       r"(build|improve|fix|finish[ -]check)", re.I)
OUR_MARKER = re.compile(r"<!-- ledgerslab-peer ([a-z0-9-]{1,40}) step=(\w+) -->")
ISSUE_REF = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)\b", re.I)


@dataclass
class Step:
    kind: str  # finish_check | improve | build | fix_trunk
    number: int
    stage_label: str | None
    reason: str

    def as_dict(self):
        return asdict(self)


def peers_on(comments: list[dict]) -> set[str]:
    """Peers that already took a step, from step lines and our markers."""
    seen = set()
    for c in comments:
        body = c.get("body") or ""
        seen |= {m.group(1).lower() for m in STEP_LINE.finditer(body)}
        seen |= {m.group(1).lower() for m in OUR_MARKER.finditer(body)}
    return seen


def _names(item) -> set[str]:
    return {lbl.get("name", "") for lbl in item.get("labels") or []}


def plan_backlog(profile: RepoProfile, pulls: list[dict], issues: list[dict],
                 me: str, touched: dict[int, set[str]] | None = None) -> dict:
    """Ordered eligible steps for peer ``me`` plus why everything else waits."""
    touched = touched or {}
    lab = profile.labels
    out = {"stopped": profile.stop_active, "trunk_red": profile.trunk_red,
           "merges_blocked": profile.trunk_red or not profile.can_merge,
           "steps": [], "skipped": {}}
    if profile.stop_active:
        out["skipped"]["*"] = "a stop switch is open"
        return out
    if profile.flow == "issue-task":
        return _issue_task_backlog(profile, issues, out)
    if profile.flow != "staged-pr-review":
        out["skipped"]["*"] = f"flow is {profile.flow}; the team's review flow is not known"
        return out
    hold = set(lab["hold"])
    stages = lab["review_stages"]
    final = set(lab["final"])
    claim = lab["claim_prefix"]
    red_issues = {i["number"] for i in issues if _names(i) & set(lab["trunk_red"])}
    me = me.lower()

    def blocked(item) -> str | None:
        names = _names(item)
        if names & hold:
            return "held: " + ", ".join(sorted(names & hold))
        if claim and any(n.startswith(claim) for n in names):
            return "claimed by " + ", ".join(sorted(n[len(claim):] for n in names
                                                    if n.startswith(claim)))
        return None

    prs = []
    for pr in sorted(pulls, key=lambda p: p["number"]):
        n, names = pr["number"], _names(pr)
        if pr.get("draft"):
            out["skipped"][n] = "draft"
            continue
        if profile.development_branch and (pr.get("base") or {}).get("ref") != \
                profile.development_branch:
            out["skipped"][n] = "does not target the development branch"
            continue
        why = blocked(pr)
        if why:
            out["skipped"][n] = why
            continue
        if names & final:
            out["skipped"][n] = "waiting for the final human/merger stage"
            continue
        stage = next((s for s in reversed(stages) if s in names), None)
        if stage is None:
            out["skipped"][n] = "no review stage label; needs triage by the team"
            continue
        if me in touched.get(n, set()):
            out["skipped"][n] = "this peer already took a step on it"
            continue
        fixes_red = bool(red_issues & {int(x) for x in ISSUE_REF.findall(
            (pr.get("title") or "") + " " + (pr.get("body") or ""))})
        kind = "finish_check" if stage == stages[-1] and len(stages) > 1 else "improve"
        prs.append((0 if fixes_red else 1, 0 if kind == "finish_check" else 1, n,
                    Step(kind, n, stage, "fixes the red development branch" if fixes_red
                         else f"labelled {stage}")))
    out["steps"] = [s for *_, s in sorted(prs, key=lambda t: t[:3])]

    ready, building = set(lab["ready"]), set(lab["building"])
    for issue in sorted(issues, key=lambda i: i["number"]):
        n, names = issue["number"], _names(issue)
        if n in red_issues and not names & building and not blocked(issue):
            out["steps"].insert(0, Step("fix_trunk", n, None, "development branch is red"))
            continue
        if not names & ready:
            continue
        why = blocked(issue)
        if why:
            out["skipped"][n] = why
        elif names & building:
            out["skipped"][n] = "already being built"
        else:
            out["steps"].append(Step("build", n, None, "ready issue"))
    out["steps"] = [s.as_dict() for s in out["steps"]]
    return out


def _issue_task_backlog(profile: RepoProfile, issues: list[dict], out: dict) -> dict:
    """Repositories that hand agents issues labelled agent-task and ready.
    Each eligible issue becomes one build task; the existing autonomous
    runtime then takes it through build, two independent reviews and CI, and
    checks trusted authors and dependencies itself."""
    lab = profile.labels
    need = set(lab["agent_task"]) | {lab["ready"][0]} if lab["ready"] else set(lab["agent_task"])
    hold = set(lab["hold"])
    pri = set(lab["priority"])
    found = []
    for issue in sorted(issues, key=lambda i: i["number"]):
        names = _names(issue)
        if not need <= names:
            continue
        if names & hold:
            out["skipped"][issue["number"]] = "held: " + ", ".join(sorted(names & hold))
            continue
        found.append((0 if names & pri else 1, issue["number"]))
    out["steps"] = [Step("build", n, None, "agent-task issue").as_dict() for _, n in sorted(found)]
    return out
