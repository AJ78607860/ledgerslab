"""Evidence states in Quadrahelm (runtime/evidence.py) and the signal for
builders of several vendors failing the same way."""
from __future__ import annotations

from runtime import evidence
from runtime.jarvis import decode_journal
from tests.test_jarvis import HEAD, KEY, REPO, make_jarvis, record

BOT = "lab-pilot[bot]"


def recs(*comments, key=KEY):
    return decode_journal(list(comments), key, issue=34, repo=REPO, bot=BOT)


ACCEPTED = [
    record("start", "ready", "peer-anthropic", "anthropic", 0),
    record("passed", "ready", "peer-anthropic", "anthropic", 1, result=HEAD, tests_passed=True),
    record("start", "review:1", "peer-google", "google", 2),
    record("passed", "review:1", "peer-google", "google", 3, result=HEAD, tests_passed=True),
    record("start", "review:2", "peer-openai", "openai", 4),
    record("passed", "review:2", "peer-openai", "openai", 5, result=HEAD, tests_passed=True),
]


def node(records, *, status="open", labels=("agent-task", "ready"), merged=False, phase=None,
         agent_task=True):
    from runtime.jarvis import task_phase
    return {"journal": records, "labels": list(labels), "status": status,
            "prs": [{"state": "merged" if merged else "open", "merged": merged or None}],
            "phase": phase or task_phase(records), "agent_task": agent_task}


def state(n):
    return evidence.classify(n)["state"]


def test_only_merged_independently_verified_signed_work_is_accepted():
    good = recs(*ACCEPTED)
    assert state(node(good, status="merged", merged=True)) == "verified_accepted"
    checks = evidence.classify(node(good, status="merged", merged=True))["checks"]
    assert checks["exact_head_ci"].startswith("enforced by the runtime's merge gate")
    # Verified but not merged: prepared, never accepted.
    assert state(node(good)) == "prepared"


def test_forged_records_are_dropped_and_prove_nothing():
    forged = [record(*r, key=b"x" * 32) if isinstance(r, tuple) else r for r in []]
    final = record("passed", "review:2", "peer-openai", "openai", 5, key=b"x" * 32,
                   result=HEAD, tests_passed=True)
    rs = recs(*ACCEPTED[:5], final, *forged)
    assert not any(r["stage"] == "review:2" and r["action"] == "passed" for r in rs)
    assert state(node(rs, status="merged", merged=True)) == "unknown"


def test_records_whose_signatures_were_not_checked_are_unknown():
    rs = recs(*ACCEPTED, key=None)
    assert all(r["verified"] is None for r in rs)
    e = evidence.classify(node(rs, status="merged", merged=True))
    assert e["state"] == "unknown" and "not checked" in e["why"]


def test_stale_verification_is_not_accepted():
    """A new build started after the verification passed: the verified work
    is not what is there now."""
    rs = recs(*ACCEPTED, record("start", "ready", "peer-anthropic", "anthropic", 6))
    assert state(node(rs, status="merged", merged=True)) == "unknown"
    assert state(node(rs)) != "prepared"


def test_a_record_for_another_issue_or_repository_is_ignored():
    wrong_issue = record("passed", "review:2", "peer-openai", "openai", 5, issue=35, result=HEAD)
    wrong_repo = record("passed", "review:2", "peer-openai", "openai", 6, repo="other/repo",
                        result=HEAD)
    rs = recs(*ACCEPTED[:5], wrong_issue, wrong_repo)
    assert state(node(rs, status="merged", merged=True)) == "unknown"


def test_a_verifier_from_the_builders_vendor_is_not_independent():
    rs = recs(*ACCEPTED[:4], record("start", "review:2", "peer-anthropic-2", "anthropic", 4),
              record("passed", "review:2", "peer-anthropic-2", "anthropic", 5, result=HEAD))
    e = evidence.classify(node(rs, status="merged", merged=True))
    assert e["state"] == "unknown" and e["checks"]["independent_verifier"] == "no"


def test_duplicated_records_change_nothing():
    rs = recs(*ACCEPTED, ACCEPTED[-1])
    assert state(node(rs, status="merged", merged=True)) == "verified_accepted"
    rs = recs(*ACCEPTED[:2], ACCEPTED[1])
    assert state(node(rs)) != "verified_accepted"


def test_missing_evidence_is_unknown_not_accepted():
    assert state(node([], status="merged", merged=True)) == "unknown"
    assert state(node([])) == "planned"
    assert evidence.classify(node([], agent_task=False)) is None   # outside the contract


def test_a_builders_own_pass_is_not_acceptance():
    """A builder saying it finished (its stage passed) is a claim, not a check."""
    rs = recs(*ACCEPTED[:2])
    for n in (node(rs), node(rs, status="merged", merged=True)):
        assert state(n) != "verified_accepted"


def test_paused_failed_running_and_cancelled():
    failed = record("failed", "ready", "peer-openai", "openai", 1, reason="the task budget ran out",
                    budget=True)
    rs = recs(record("start", "ready", "peer-openai", "openai", 0), failed)
    paused = evidence.classify(node(rs, labels=("agent-task", "ready", "needs-human")))
    assert paused["state"] == "pending_authorisation" and "budget ran out" in paused["why"]
    assert state(node(rs)) == "failed"
    assert state(node(recs(ACCEPTED[0]), phase={"state": "working", "function": "build"})) == "running"
    assert state(node(recs(ACCEPTED[0]), phase={"state": "stalled"})) == "unknown"
    assert state(node(rs, status="closed")) == "cancelled"


def test_counts_cover_every_state_and_skip_tasks_outside_the_contract():
    out = evidence.counts([{"evidence": {"state": "unknown"}}, {"evidence": None}, {}])
    assert set(out) == set(evidence.STATES) and out["unknown"] == 1 and sum(out.values()) == 1


# -- the signal: builders from several vendors failing the same way ----------

def _failures(spec):
    """#172 on 20 Dec 2026: three OpenAI builds and two Anthropic builds, each
    'it abandoned the task; tests did not pass', then the budget ran out."""
    out, n = [], 0
    for vendor, usd in spec:
        out.append(record("start", "ready", f"peer-{vendor}", vendor, n)); n += 1
        out.append(record("failed", "ready", f"peer-{vendor}", vendor, n, usd=usd,
                          reason="it abandoned the task; tests did not pass")); n += 1
    return out


def test_the_same_failure_from_two_vendors_is_raised_with_its_spend(tmp_path):
    j, reader = make_jarvis(tmp_path)
    reader.journal = _failures([("openai", 0.41), ("openai", 0.55), ("openai", 0.75),
                                ("anthropic", 1.33)])
    reader.issue["labels"].append({"name": "needs-human"})
    state_ = j.poll()
    hits = [x for x in state_["signals"] if x["kind"] == "same_failure"]
    assert len(hits) == 1 and hits[0]["level"] == "critical"
    assert "2 vendors" in hits[0]["text"] and "4 times" in hits[0]["text"]
    assert "tests failing" in hits[0]["text"]
    assert "$3.04 signed" in hits[0]["evidence"][1]
    task = next(t for t in state_["tasks"] if t["number"] == 34)
    assert task["evidence"]["state"] == "pending_authorisation"
    assert state_["summary"]["evidence"]["pending_authorisation"] >= 1


def test_one_vendor_failing_repeatedly_is_not_an_environment_signal(tmp_path):
    j, reader = make_jarvis(tmp_path)
    reader.journal = _failures([("openai", 0.4)] * 4)
    assert not [x for x in j.poll()["signals"] if x["kind"] == "same_failure"]


def test_unsigned_costs_are_named_not_counted_as_zero(tmp_path):
    j, reader = make_jarvis(tmp_path)
    reader.journal = _failures([("openai", None), ("anthropic", 1.0), ("google", 0.5)])
    hit = next(x for x in j.poll()["signals"] if x["kind"] == "same_failure")
    assert "$1.50 signed, 1 attempt(s) with no signed cost" in hit["evidence"][1]
