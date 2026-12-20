"""Money helpers. Amounts are whole pence (int)."""


def add(a: int, b: int) -> int:
    return a + b


def format_gbp(pence: int) -> str:
    if type(pence) is not int:
        raise TypeError("pence must be an int")
    pounds, rest = divmod(abs(pence), 100)
    sign = "-" if pence < 0 else ""
    return f"£{sign}{pounds:,}.{rest:02d}"
