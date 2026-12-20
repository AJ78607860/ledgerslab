from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation


def invoice_vat(lines: list[int], rate: str) -> int:
    """VAT in pence for an invoice: net total x rate, to the nearest penny."""
    try:
        r = Decimal(rate)
    except (InvalidOperation, TypeError):
        raise ValueError("the rate must be a decimal string") from None
    if not 0 <= r <= 1:
        raise ValueError("the rate must be between 0 and 1")
    if any(type(net) is not int for net in lines):
        raise ValueError("net amounts must be whole pence")
    return int((Decimal(sum(lines)) * r).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
