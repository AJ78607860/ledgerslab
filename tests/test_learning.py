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
