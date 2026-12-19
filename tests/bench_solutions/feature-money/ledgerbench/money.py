"""Money helpers. Amounts are whole pence (int)."""


def add(a: int, b: int) -> int:
    return a + b


def format_gbp(pence: int) -> str:
    if type(pence) is not int:
        raise TypeError("pence must be an int")
    sign = "-" if pence < 0 else ""
    pounds, rest = divmod(abs(pence), 100)
    return f"{sign}£{pounds:,}.{rest:02d}"
