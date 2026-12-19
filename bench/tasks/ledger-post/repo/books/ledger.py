"""Double-entry ledger. Amounts are whole pence (int)."""


class Ledger:
    def __init__(self, chart: dict):
        self.chart = dict(chart)

    def post(self, lines):
        raise NotImplementedError

    def balance(self, code: str) -> int:
        raise NotImplementedError

    def trial_balance(self) -> dict:
        raise NotImplementedError
