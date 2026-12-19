import pytest

from books.chart import CHART
from books.errors import BadLine, EmptyJournal, JournalError, Unbalanced, UnknownAccount
from books.ledger import Ledger

SALE = [("1100", 12000, 0), ("4000", 0, 10000), ("2200", 0, 2000)]


def test_post_and_balances():
    ledger = Ledger(CHART)
    ledger.post(SALE)
    ledger.post([("1000", 12000, 0), ("1100", 0, 12000)])
    assert ledger.balance("1000") == 12000
    assert ledger.balance("1100") == 0
    assert ledger.balance("4000") == -10000
    assert ledger.balance("5000") == 0
    tb = ledger.trial_balance()
    assert set(tb) == set(CHART) and sum(tb.values()) == 0 and tb["2200"] == -2000


@pytest.mark.parametrize("lines,error", [
    ([], EmptyJournal),
    ([("1000", 100, 0)], EmptyJournal),
    ([("1000", 100, 0), ("9999", 0, 100)], UnknownAccount),
    ([("1000", 100, 100), ("4000", 0, 0)], BadLine),
    ([("1000", 0, 0), ("4000", 0, 0)], BadLine),
    ([("1000", -100, 0), ("4000", 0, -100)], BadLine),
    ([("1000", 1.5, 0), ("4000", 0, 1.5)], BadLine),
    ([("1000", True, 0), ("4000", 0, True)], BadLine),
    ([("1000", 100, 0), ("4000", 0, 99)], Unbalanced),
])
def test_rejected_journals_change_nothing(lines, error):
    ledger = Ledger(CHART)
    ledger.post(SALE)
    before = ledger.trial_balance()
    with pytest.raises(error):
        ledger.post(lines)
    assert issubclass(error, JournalError)
    assert ledger.trial_balance() == before


def test_a_later_bad_line_rolls_back_earlier_ones():
    ledger = Ledger(CHART)
    with pytest.raises(UnknownAccount):
        ledger.post([("1000", 100, 0), ("4000", 0, 50), ("9999", 0, 50)])
    assert ledger.balance("1000") == 0 and sum(ledger.trial_balance().values()) == 0


def test_ledgers_do_not_share_state():
    a, b = Ledger(CHART), Ledger(CHART)
    a.post(SALE)
    assert b.balance("1100") == 0
