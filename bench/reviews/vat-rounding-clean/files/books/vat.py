from decimal import ROUND_HALF_UP, Decimal, InvalidOperation


def invoice_vat(lines: list[int], rate: str) -> int:
    """VAT in pence: per line, net x rate rounded half away from zero, summed."""
    try:
        r = Decimal(rate)
        if not 0 <= r <= 1:
            raise ValueError("the rate must be between 0 and 1")
    except (InvalidOperation, TypeError):
        raise ValueError("the rate must be a decimal string") from None
    total = 0
    for net in lines:
        if type(net) is not int:
            raise ValueError("net amounts must be whole pence")
        total += int((Decimal(net) * r).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return total
