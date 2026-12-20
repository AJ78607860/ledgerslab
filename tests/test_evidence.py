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
         agent_task=True, merged_head=HEAD):
    from runtime.jarvis import task_phase
    return {"journal": records, "labels": list(labels), "status": status,
            "prs": [{"state": "merged" if merged else "open", "merged": merged or None, "head": merged_head}],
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
    final = record("passed", "review:2", "peer-openai", "openai", 5, key=b"x" * 32,
                   result=HEAD, tests_passed=True)
    rs = recs(*ACCEPTED[:5], final)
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



# -- independent QA of f081802 -------------------------------------------------

def test_any_record_after_the_verification_stops_acceptance():
    for action, extra in (("failed", {"reason": "x"}), ("rejected", {"findings": "x"}),
                          ("released", {})):
        rs = recs(*ACCEPTED, record(action, "review:2", "peer-openai", "openai", 6, **extra))
        e = evidence.classify(node(rs, status="merged", merged=True))
        assert e["state"] == "unknown" and e["checks"]["nothing_after_verification"] == "no", action


def test_no_build_record_or_an_unnamed_builder_proves_no_independence():
    lone = recs(*ACCEPTED[4:])                                    # only the verification
    e = evidence.classify(node(lone, status="merged", merged=True))
    assert e["state"] == "unknown" and e["checks"]["independent_verifier"] == "builder unknown"
    unnamed = recs(record("start", "ready", "peer-x", "", 0), record("passed", "ready", "peer-x", "", 1),
                   *ACCEPTED[2:])
    assert state(node(unnamed, status="merged", merged=True)) == "unknown"
    assert state(node(lone, status="merged", merged=True, agent_task=False)) == "unknown"


def test_classification_uses_the_whole_journal_not_the_newest_30(tmp_path):
    """Google built it; 16 challenger rounds later Google also verified it.
    The newest 30 records alone hide the build."""
    j, reader = make_jarvis(tmp_path)
    rs = [record("start", "ready", "peer-google", "google", 0),
          record("passed", "ready", "peer-google", "google", 1, result=HEAD)]
    n = 2
    for _ in range(16):
        rs += [record("start", "review:1", "peer-openai", "openai", n),
               record("passed", "review:1", "peer-openai", "openai", n + 1, result=HEAD)]
        n += 2
    rs += [record("start", "review:2", "peer-google-2", "google", n),
           record("passed", "review:2", "peer-google-2", "google", n + 1, result=HEAD)]
    for i, c in enumerate(rs):              # minutes run past 59: keep times valid and ordered
        c["created_at"] = f"2027-01-15T{8 + i // 60:02d}:{i % 60:02d}:00Z"
    reader.journal = rs
    reader.issue.update(state="closed")
    original = reader.get

    def merged(path):
        out = original(path)
        if "/pulls?" in path:
            out = [{**p, "state": "closed", "merged_at": "2027-01-15T09:00:00Z"} for p in out]
        return out
    reader.get = merged
    task = next(t for t in j.poll()["tasks"] if t["number"] == 34)
    assert len(task["journal"]) == 30
    assert task["evidence"]["state"] != "verified_accepted"
    assert task["evidence"]["checks"]["independent_verifier"] == "no"


def test_a_failed_attempt_still_asks_for_attention(tmp_path):
    j, reader = make_jarvis(tmp_path)
    reader.journal = _failures([("openai", 0.4)])
    original = reader.get
    reader.get = lambda p: {"workflow_runs": []} if "/actions/runs?" in p else original(p)
    task = next(t for t in j.poll()["tasks"] if t["number"] == 34)
    assert task["phase"]["state"] == "failed"
    assert task["attention"]["level"] == "warning" and "tests did not pass" in task["attention"]["reason"]


def test_the_signal_clears_once_the_task_recovers(tmp_path):
    j, reader = make_jarvis(tmp_path)
    reader.journal = _failures([("openai", 0.41), ("openai", 0.55), ("anthropic", 1.33)]) + [
        record("start", "ready", "peer-anthropic", "anthropic", 10),
        record("passed", "ready", "peer-anthropic", "anthropic", 11, result=HEAD, tests_passed=True)]
    assert not [x for x in j.poll()["signals"] if x["kind"] == "same_failure"]


def test_two_failure_kinds_on_one_task_give_one_signal(tmp_path):
    j, reader = make_jarvis(tmp_path)
    rs, n = [], 0
    for vendor in ("openai", "anthropic", "google"):
        rs += [record("start", "ready", f"peer-{vendor}", vendor, n),
               record("failed", "ready", f"peer-{vendor}", vendor, n + 1, usd=0.1,
                      reason="tests did not pass; step limit reached")]
        n += 2
    reader.journal = rs
    hits = [x for x in j.poll()["signals"] if x["kind"] == "same_failure"]
    assert len(hits) == 1 and len({x["id"] for x in hits}) == 1


def test_accepted_only_when_the_verified_commit_is_the_merged_commit():
    """Codex review of #177: a verifier passed one commit and another was merged.
    That is not acceptance: the merged head must match the signed verification."""
    good = recs(*ACCEPTED)
    other = "b" * 40
    n = node(good, status="merged", merged=True, merged_head=other)
    assert state(n) == "unknown"
    assert evidence.classify(n)["checks"]["verified_head_merged"] == "no"
    for missing in (None, ""):
        n = node(good, status="merged", merged=True, merged_head=missing)
        assert state(n) == "unknown"
        assert evidence.classify(n)["checks"]["verified_head_merged"] == "unknown"
    assert state(node(good, status="merged", merged=True, merged_head=HEAD.upper())) == "verified_accepted"


def test_every_merged_pr_must_be_the_verified_commit():
    """QA of #177: a second, unverified merged PR on the same task is not accepted;
    a closed, unmerged PR with the verified head proves nothing; only `result` counts."""
    good = recs(*ACCEPTED)
    other = "b" * 40

    def with_prs(prs):
        n = node(good, status="merged", merged=True)
        n["prs"] = prs
        return n
    two = with_prs([{"state": "merged", "merged": True, "head": HEAD},
                    {"state": "merged", "merged": True, "head": other}])
    assert state(two) == "unknown" and evidence.classify(two)["checks"]["verified_head_merged"] == "no"
    closed = with_prs([{"state": "merged", "merged": True, "head": other},
                       {"state": "closed", "merged": None, "head": HEAD}])
    assert state(closed) == "unknown"
    short = with_prs([{"state": "merged", "merged": True, "head": HEAD[:7]}])
    assert state(short) == "unknown"
    assert state(with_prs([{"state": "merged", "merged": True, "head": HEAD},
                           {"state": "closed", "merged": None, "head": other}])) == "verified_accepted"
    # Only the signed outcome counts: a verification record without `result` proves no commit.
    no_result = [r for r in ACCEPTED[:-1]] + [record("passed", "review:2", "peer-openai", "openai", 5,
                                                      head=HEAD, tests_passed=True)]
    n = node(recs(*no_result), status="merged", merged=True)
    assert state(n) == "unknown" and evidence.classify(n)["checks"]["verified_head_merged"] == "unknown"


def test_a_merged_pr_with_no_known_head_makes_acceptance_unknown():
    n = node(recs(*ACCEPTED), status="merged", merged=True)
    n["prs"] = [{"state": "merged", "merged": True, "head": HEAD}, {"state": "merged", "merged": True, "head": None}]
    assert state(n) == "unknown" and evidence.classify(n)["checks"]["verified_head_merged"] == "unknown"
