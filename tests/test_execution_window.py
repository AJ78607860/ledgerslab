"""Synthetic scheduling only. No GitHub writes, provider calls or worker host."""
import json

import pytest

from runtime import autonomous
from runtime.__main__ import main
from runtime.workforce import execution_window


def queue(items):
    return {"tasks": [n for n, _ in items], "budgets": {str(n): c for n, c in items}}


def test_cost_and_capacity_defer_distinct_tails():
    found = queue([(1, 0), (2, 2), (3, 3), (4, 50), (5, 1)])
    batch = execution_window(found, 5, 2)
    assert batch["tasks"] == [1, 2]
    assert batch["deferred_for_capacity"] == [3]
    assert batch["deferred_for_budget"] == [4, 5]
    assert batch["workforce"]["reserved_usd"] == 2
    assert found["tasks"] == [1, 2, 3, 4, 5]
    assert execution_window(found, 0, 5)["tasks"] == [1]
    assert execution_window(found, 5, 0)["tasks"] == []
    assert execution_window({**found, "stopped": True}, 5, 5)["tasks"] == []
    assert execution_window({**found, "on": False}, 5, 5)["tasks"] == []
    with pytest.raises(KeyError):
        execution_window({"tasks": [1], "budgets": {}}, 100, 5)


def test_discovery_limits_the_actual_matrix(monkeypatch, capsys):
    monkeypatch.setenv("LEDGERSLAB", json.dumps(dict(on=True, parallel=2, weekly_usd=10, trusted_ids=[1])))
    monkeypatch.setenv("LEDGERSLAB_REPOSITORY", "example/synthetic")
    monkeypatch.delenv("LEDGERSLAB_EXECUTOR", raising=False)
    monkeypatch.setattr(autonomous, "discover", lambda *a, **kw: queue([(1, 5), (2, 6), (3, 1)]))
    assert main(["--state", ":memory:", "run", "--discover"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["tasks"] == [1] and result["parallel"] == 1
    assert result["deferred_for_budget"] == [2, 3]


def test_one_hundred_thousand_items_in_rediscovered_batches():
    # Synthetic source only. Each sweep carries at most two windows of candidates.
    completed = set()
    offset = 1
    widths = (1, 5, 10, 50, 100, 50)
    sweeps = 0
    while offset <= 100_000:
        width = widths[sweeps % len(widths)]
        items = [(n, 1) for n in range(offset, min(100_001, offset + width * 2))]
        found = queue([items[0], *items])
        batch = execution_window(found, width, width)
        assert batch["teams"] == min(width, len(items))
        assert batch["workforce"]["reserved_usd"] <= width
        assert not completed.intersection(batch["tasks"])
        completed.update(batch["tasks"])
        offset += batch["teams"]
        sweeps += 1
    assert len(completed) == 100_000
    assert execution_window(queue([]), 100, 100)["teams"] == 0


def test_free_closures_are_not_stranded_behind_a_blocked_build():
    found = queue([(10, 40), (11, 0), (12, 1), (13, 0)])
    batch = execution_window(found, 2, 2)
    assert batch["tasks"] == [11, 13]
    assert batch["deferred_for_budget"] == [10, 12]
    assert batch["workforce"]["reserved_usd"] == 0
