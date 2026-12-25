"""Learning from failures: impossible tasks stop early and become lessons."""
from runtime.__main__ import pause_advice, pause_class
from runtime.live_pilot import failure_summary, impossible
from runtime.memory import OUT_OF_SCOPE, lesson_from_failures

BLOCKED = "blocked by protected test tests/test_hosting.py"


def test_failure_summary_names_the_protected_test():
    events = [{"stage": "ready", "vendor": "google", "failure": "blocked by a protected test",
               "blocked_by": ["tests/test_hosting.py", "not/a/test.txt"], "tests_passed": False}]
    summary = failure_summary(events, "google")
    assert BLOCKED in summary and "not/a/test" not in summary
    assert "tests did not pass" in summary


def test_two_vendors_blocked_by_the_same_test_is_impossible():
    one = [{"stage": "ready", "vendor": "google", "reason": f"step limit reached; {BLOCKED}"}]
    assert impossible(one) is None                                   # one vendor: keep going
    same_vendor = one + [{"stage": "ready", "vendor": "google", "reason": BLOCKED}]
    assert impossible(same_vendor) is None                           # still one vendor
    two = one + [{"stage": "ready", "vendor": "openai", "reason": BLOCKED}]
    assert impossible(two) == "tests/test_hosting.py"
    other_stage = [{**f, "stage": "review:1"} for f in two]
    assert impossible(other_stage) is None
    different = one + [{"stage": "ready", "vendor": "openai",
                        "reason": "blocked by protected test tests/test_jarvis.py"}]
    assert impossible(different) is None                             # not the same test


def test_the_impossible_pause_has_its_own_class_and_advice():
    report = {"error": "impossible as written: builders from two vendors were blocked by "
                       "protected test tests/test_hosting.py"}
    assert pause_class(report) == "impossible"
    assert "two vendors" in pause_advice(report)


def test_a_failed_task_becomes_a_policy_safe_lesson_from_runtime_facts_only():
    lesson = lesson_from_failures([
        {"stage": "ready", "vendor": "google", "reason": f"16 unreadable replies; {BLOCKED}"},
        {"stage": "ready", "vendor": "openai", "reason": BLOCKED},
        {"stage": "review:1", "vendor": "anthropic", "reason": "ignored at review"},
    ], issue=55, title="Overview API: cohorts", outcome="impossible")
    assert lesson.kind == "failure" and lesson.status == "unverified"
    assert lesson.applies_to == ["tests/test_hosting.py"] and lesson.confidence == 0.8
    assert "google" in lesson.text and "openai" in lesson.text and "anthropic" not in lesson.text
    assert lesson.evidence == {"issue": 55, "outcome": "impossible", "vendors": ["google", "openai"]}
    assert not OUT_OF_SCOPE.search(lesson.text)


def test_budget_failures_are_reworded_so_the_lesson_is_kept():
    lesson = lesson_from_failures([{"stage": "ready", "vendor": "google",
                                    "reason": "the task budget ran out"}],
                                  issue=59, title="Stalled", outcome="builders-exhausted")
    assert "funds ran out" in lesson.text and not OUT_OF_SCOPE.search(lesson.text)


def test_no_failures_no_lesson():
    assert lesson_from_failures([], issue=1, title="x", outcome="impossible") is None
    assert lesson_from_failures([{"stage": "ready", "vendor": "", "reason": "x"}],
                                issue=1, title="x", outcome="impossible") is None


def test_check_incident_requires_matching_evidence_and_preserves_unknown_cost():
    from runtime.policy import SILENT_FAILURE

    def candidate(items):
        return lesson_from_failures(items, issue=182, title="Worker concurrency",
                                    outcome="checks-exhausted")

    r = {"stage": "review:1", "vendor": "google", "head": "a" * 40,
         "reason": SILENT_FAILURE + "; 6 unreadable replies", "usd": 0.1912}
    for change in ({"head": None}, {"stage": "ready"}, {"vendor": "unknown"},
                   {"reason": "tests failed"}):
        assert candidate([{**r, **change}]) is None
    assert candidate([r, {**r, "head": "b" * 40}]) is None
    lesson = candidate([r, {**r, "usd": None}])
    assert lesson.status == "unverified" and not OUT_OF_SCOPE.search(lesson.text)
    assert lesson.evidence["usd"] is None and lesson.evidence["priced_attempts"] == 1
    assert "no verdict" in lesson.text


def _empty_review(**change):
    from runtime.policy import SILENT_FAILURE
    return {"issue": 190, "action": "failed", "stage": "review:1", "vendor": "google", "head": "a" * 40,
            "reason": SILENT_FAILURE + "; 6 unreadable replies", "usd": 0.2,
            "unreadable": {"empty": 6}, "summary": "SOURCE TEXT", **change}


def _incident(items):
    return lesson_from_failures(items, issue=190, title="Repeated empty reviews",
                                outcome="checks-exhausted")


def test_three_empty_reviews_are_one_incident_with_cost_coverage_and_references():
    lesson = _incident([_empty_review(attempt=1), _empty_review(attempt=2, usd=None),
                        _empty_review(attempt=3, usd=0.1)])
    e = lesson.evidence
    assert (e["stage"], e["vendor"], e["attempts"]) == ("review:1", "google", 3)
    assert e["cost_coverage"] == "partial" and e["priced_attempts"] == 2 and e["usd"] is None
    assert e["references"] == [{"attempt": 1, "usd": 0.2, "empty_replies": 6},
                               {"attempt": 2, "usd": None, "empty_replies": 6},
                               {"attempt": 3, "usd": 0.1, "empty_replies": 6}]
    assert lesson.status == "unverified" and "no verdict on the code" in lesson.text
    assert "SOURCE TEXT" not in repr(lesson)
    assert _incident([_empty_review(), _empty_review()]).evidence["cost_coverage"] == "full"
    none = _incident([_empty_review(usd=None)]).evidence
    assert none["cost_coverage"] == "none" and none["usd"] is None


def test_malformed_or_mixed_check_records_give_no_candidate_and_no_error():
    good = _empty_review()
    for bad in ({**good, "stage": ["review:1"]}, {**good, "vendor": {"a": 1}}, {**good, "head": 7},
                {**good, "head": None}, {**good, "issue": 191}, {**good, "reason": 5}, "text", None):
        assert _incident([bad]) is None
    for other in ({**good, "issue": 191}, {**good, "stage": "redteam"}, None):
        assert _incident([good, other]) is None
    for counts in (None, 6, {"empty": "6"}, {"empty": True}, {"empty": -1}, {}):
        assert _incident([{**good, "unreadable": counts}]).evidence["references"][0]["empty_replies"] is None
    for usd in ("0.2", True, -1, float("nan"), float("inf")):
        assert _incident([{**good, "usd": usd}]).evidence["cost_coverage"] == "none"


def test_the_live_pilot_passes_its_signed_records_to_the_incident(monkeypatch):
    """The path the runtime takes: PilotRunner.learn_failure -> memory."""
    import types
    from runtime import live_pilot
    kept = []
    runner = types.SimpleNamespace(memory=types.SimpleNamespace(record=lambda x: kept.append(x) or True),
                                   events=[])
    owner = next(c for c in vars(live_pilot).values() if isinstance(c, type) and "learn_failure" in vars(c))
    owner.learn_failure(runner, types.SimpleNamespace(issue=190, title="t"),
                        [_empty_review()] * 3, "checks-exhausted")
    assert len(kept) == 1 and len(kept[0].evidence["references"]) == 3
    assert runner.events == [{"stage": "learn", "status": "failure lesson recorded"}]
