from .errors import BadLine, EmptyJournal, Unbalanced, UnknownAccount


class Ledger:
    def __init__(self, chart):
        self.chart, self.b = dict(chart), {c: 0 for c in chart}

    def post(self, lines):
        if len(lines) < 2:
            raise EmptyJournal()
        if sum(d for _, d, _ in lines) != sum(c for _, _, c in lines):
            raise Unbalanced()
        for code, d, c in lines:
            if code not in self.chart:
                raise UnknownAccount(code)
            if type(d) is not int or type(c) is not int or d < 0 or c < 0 or (d > 0) == (c > 0):
                raise BadLine(code)
            self.b[code] += d - c

    def balance(self, code):
        return self.b.get(code, 0)

    def trial_balance(self):
        return dict(self.b)
