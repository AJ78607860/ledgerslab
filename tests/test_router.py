"""The model router: measured choice of builder, benching, exploration."""
from runtime import router
from runtime.router import Route, VendorStats, build_stats, recommend, route

V = ["anthropic", "google", "openai"]
EMPTY = "the model kept sending empty replies; 9 unreadable replies"


def rec(vendor, action, usd, reason=None, stage="ready"):
    r = {"stage": stage, "action": action, "vendor": vendor, "usd": usd}
    if reason:
        r["reason"] = reason
    return r


def test_stats_count_settled_build_attempts_only():
    tasks = {1: [rec("google", "start", 0), rec("google", "failed", 1.77, EMPTY),
                 rec("google", "passed", 2.04), rec("openai", "passed", 0.5, stage="review:1")],
             2: [rec("openai", "failed", 1.0, "step limit reached"), rec("x", "passed", "bad")]}
    stats = build_stats(tasks)
    assert stats["google"].as_dict() == {"attempts": 2, "passed": 1, "broken": 1, "usd": 3.81}
    assert stats["openai"].as_dict() == {"attempts": 1, "passed": 0, "broken": 0, "usd": 1.0}
    assert stats["x"].usd == 0.0


def test_too_little_data_keeps_the_rotation():
    r = route({"google": VendorStats(2, 2, 0, 1.0)}, V, 7)
    assert r.builder is None and "too little data" in r.reason


def test_the_cheapest_vendor_per_passed_build_is_preferred():
    stats = {"anthropic": VendorStats(4, 4, 0, 8.0),     # $2.00 per pass
             "google": VendorStats(4, 2, 0, 6.0),        # $3.00 per pass
             "openai": VendorStats(4, 4, 0, 4.0)}        # $1.00 per pass
    r = route(stats, V, 7)
    assert r.builder == "openai" and r.avoid == [] and "4 of 4" in r.reason


def test_a_vendor_whose_model_keeps_failing_is_benched():
    stats = {"anthropic": VendorStats(3, 3, 0, 6.0),
             "google": VendorStats(4, 1, 3, 0.4),        # cheap, but its model keeps stopping
             "openai": VendorStats(3, 2, 0, 4.0)}
    r = route(stats, V, 7)
    assert r.avoid == ["google"] and r.builder != "google"
    # Too few attempts to judge: not benched.
    assert route({**stats, "google": VendorStats(2, 0, 2, 0.4)}, V, 7).avoid == []


def test_exploration_rotates_but_never_to_a_benched_vendor():
    stats = {"anthropic": VendorStats(4, 4, 0, 8.0), "google": VendorStats(4, 0, 4, 2.0),
             "openai": VendorStats(4, 4, 0, 4.0)}
    explore = [n for n in range(1, 40) if n % router.EXPLORE_EVERY == 0]
    picks = {route(stats, V, n).builder for n in explore}
    assert picks == {"anthropic", "openai"}             # both healthy vendors keep being measured
    assert all("exploring" in route(stats, V, n).reason for n in explore)


def test_a_new_vendor_is_neither_favoured_nor_written_off():
    stats = {"anthropic": VendorStats(6, 3, 0, 9.0), "google": VendorStats(0, 0, 0, 0.0),
             "openai": VendorStats(6, 3, 0, 9.0)}
    r = route(stats, V, 7)
    assert r.builder == "anthropic"           # the prior equals the average; evidence breaks the tie
    stats["anthropic"] = VendorStats(6, 1, 0, 9.0)
    assert route(stats, V, 7).builder == "openai"       # a poor record loses
    # An untried vendor scores the average of the others: better than a poor
    # record, worse than a good one.
    stats = {"anthropic": VendorStats(6, 1, 0, 9.0), "google": VendorStats(0, 0, 0, 0.0),
             "openai": VendorStats(6, 6, 0, 3.0)}
    assert route(stats, V, 7).builder == "openai"
    # With no one better to compare against, evidence breaks the tie.
    assert route(stats, ["anthropic", "google"], 7).builder == "anthropic"


def test_every_vendor_failing_rotates():
    stats = {v: VendorStats(4, 0, 4, 1.0) for v in V}
    r = route(stats, V, 7)
    assert r.builder is None and r.avoid == []


def test_recommend_skips_the_task_itself_and_unreadable_history():
    seen = []

    def read(n):
        seen.append(n)
        if n == 3:
            raise OSError("down")
        return [rec("openai", "passed", 1.0)] * 3

    r = recommend(read, [7, 1, 2, 3], V, 7)
    assert seen == [1, 2, 3] and isinstance(r, Route)
    assert r.stats["openai"]["attempts"] == 6 and r.builder == "openai"
