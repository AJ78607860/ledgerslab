"""Evidence states: what a task's signed records actually prove.

A read-only reading of evidence the runtime already keeps. It never decides
anything and never writes. Its one rule: nothing is ``verified_accepted``
unless every check below holds. A tool's "ok", a signed intent to act, a
model's own claim that it finished, or work that is prepared but not merged
are never counted as accepted.

States, in the order they are decided:

- ``cancelled``: closed without a merge.
- ``unknown``: the records cannot be trusted or read as they stand: their
  signatures were not checked (no hand-over key here), or a stage has no
  outcome and its run has ended (stalled). Unknown is never counted as
  accepted, and never as zero.
- ``verified_accepted``: merged, every record signature-checked, the last
  verification passed, nothing started after it, and the verifier's vendor
  built none of the work. Continuous integration (CI) on the exact head is
  enforced by the runtime's merge gate before it merges; it is not
  re-checked here, and the checks say so.
- ``running``: a stage is under way.
- ``prepared``: verified but not merged (waiting for a person or the merge).
- ``pending_authorisation``: waiting for a person (a hold or needs-human
  label, or approval).
- ``failed``: rejected, out of retries, or its last attempt failed.
- ``planned``: an agent task with no records yet.

Tasks that are not agent tasks and have no records are outside this
contract and get no state (None).
"""
from __future__ import annotations

STATES = ("planned", "pending_authorisation", "running", "prepared", "failed", "unknown",
          "cancelled", "verified_accepted")
LABELS = {"planned": "Planned", "pending_authorisation": "Waiting for you", "running": "Running",
          "prepared": "Prepared, not accepted", "failed": "Failed", "unknown": "Unknown",
          "cancelled": "Cancelled", "verified_accepted": "Verified and accepted"}
HOLD = ("hold", "needs-aj", "needs-human", "design:needed")
BUILD = "ready"
VERIFY = "review:2"


def _state(state: str, why: str, checks: dict) -> dict:
    return {"state": state, "label": LABELS[state], "why": why, "checks": checks}


def _head_check(final: dict | None, prs: list) -> str:
    """Whether the verified commit is the head of every merged pull request."""
    if not final:
        return "not yet"
    verified = (final.get("result") or "").lower()   # the signed outcome, not the stage's input head
    merged = {(p.get("head") or "").lower() for p in prs if p.get("state") == "merged" or p.get("merged")}
    if not verified or not merged or "" in merged:   # a merged PR with no known head is unknown, not a match
        return "unknown"
    # Every merged pull request must be exactly the verified commit: a second,
    # unverified merge on the same task is not covered by this verification.
    return "yes" if merged == {verified} else "no"


def classify(task: dict) -> dict | None:
    """The evidence state of one Quadrahelm task node (see ``Jarvis._build``)."""
    records = task.get("journal") or []
    labels = set(task.get("labels") or [])
    if not records and not task.get("agent_task"):
        return None
    merged = task.get("status") == "merged" or any(
        p.get("state") == "merged" or p.get("merged") for p in task.get("prs") or [])
    phase = task.get("phase") or {}
    finals = [i for i, r in enumerate(records) if r.get("action") == "passed" and r.get("stage") == VERIFY]
    final = records[finals[-1]] if finals else None
    builds = [r for r in records if r.get("stage") == BUILD]
    builders = {r.get("vendor") for r in builds}
    signed = bool(records) and all(r.get("verified") is True for r in records)
    checks = {
        "signed": "yes" if signed else ("no records" if not records else "not checked"),
        "final_verification": "passed" if final else "not yet",
        # The verification must be the last word: any record after it (a new
        # stage, a failure, a rejection or a release) means it may not
        # describe what was merged.
        "nothing_after_verification": (
            "yes" if final and finals[-1] == len(records) - 1 else "no" if final else "not yet"),
        # Independence needs a known builder: no signed build record, or one
        # that does not name its vendor, proves nothing about independence.
        "independent_verifier": (
            "not yet" if not final
            else "builder unknown" if not builds or None in builders or "" in builders
            else "yes" if final.get("vendor") and final.get("vendor") not in builders else "no"),
        "merged": "yes" if merged else "no",
        # The verifier's signed head must be exactly the commit that was merged
        # (Codex review of #177): otherwise the verdict is about other code.
        "verified_head_merged": _head_check(final, task.get("prs") or []) if merged else "not yet",
        "exact_head_ci": "enforced by the runtime's merge gate; not re-checked here",
    }

    if task.get("status") == "closed" and not merged:
        return _state("cancelled", "Closed without a merge.", checks)
    if records and not signed:
        return _state("unknown", "Signatures were not checked here, so the records prove nothing yet.",
                      checks)
    if phase.get("state") == "stalled":
        return _state("unknown", "A stage started and has no outcome, and its run has ended.", checks)
    if merged:
        missing = [k for k in ("final_verification", "nothing_after_verification",
                               "independent_verifier", "verified_head_merged") if checks[k] not in ("yes", "passed")]
        if not records:
            return _state("unknown", "Merged, but there is no signed journal to verify.", checks)
        if missing:
            return _state("unknown", "Merged, but not all acceptance checks hold: "
                          + ", ".join(k.replace("_", " ") for k in missing) + ".", checks)
        return _state("verified_accepted", "Merged after an independent verifier passed this exact "
                      "work, with every record signature-checked.", checks)
    if phase.get("state") == "working":
        return _state("running", f"{(phase.get('function') or 'a stage').capitalize()} is under way.",
                      checks)
    if final and checks["nothing_after_verification"] == "yes":
        return _state("prepared", "Verified, not yet merged. Not counted as accepted until it is.",
                      checks)
    last = records[-1] if records else {}
    if labels & set(HOLD) or task.get("status") == "awaiting approval" or phase.get("state") == "halted":
        reason = last.get("reason") if last.get("action") == "failed" else None
        return _state("pending_authorisation", "Waiting for a person"
                      + (f": the last attempt stopped because {reason}." if reason else "."), checks)
    if (phase.get("state") == "rejected" or task.get("status") == "failed"
            or last.get("action") == "failed"):
        return _state("failed", last.get("reason") or last.get("findings")
                      or "Rejected or out of retries.", checks)
    if not records:
        return _state("planned", "An agent task with no signed records yet.", checks)
    return _state("unknown", "The records do not show a clear state.", checks)


def counts(tasks) -> dict:
    """How many tasks are in each state; tasks outside the contract are not counted."""
    out = {state: 0 for state in STATES}
    for task in tasks:
        evidence = task.get("evidence")
        if evidence:
            out[evidence["state"]] += 1
    return out
