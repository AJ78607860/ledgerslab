"""Double-entry ledger. Amounts are whole pence (int)."""
from .errors import BadLine, EmptyJournal, Unbalanced, UnknownAccount


class Ledger:
    def __init__(self, chart: dict):
        self.chart = dict(chart)
        self._balances = {code: 0 for code in self.chart}

    def post(self, lines):
        lines = list(lines)
        if len(lines) < 2:
            raise EmptyJournal("a journal needs at least two lines")
        if sum(d for _, d, _ in lines) != sum(c for _, _, c in lines):
            raise Unbalanced("debits and credits differ")
        for code, debit, credit in lines:
            if code not in self.chart:
                raise UnknownAccount(code)
            for amount in (debit, credit):
                if type(amount) is not int or amount < 0:
                    raise BadLine(code)
            if (debit > 0) == (credit > 0):
                raise BadLine(code)
            self._balances[code] += debit - credit

    def balance(self, code: str) -> int:
        return self._balances.get(code, 0)

    def trial_balance(self) -> dict:
        return dict(self._balances)
