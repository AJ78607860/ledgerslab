from decimal import ROUND_HALF_EVEN, Decimal


def invoice_vat(lines, rate):
    r = Decimal(rate)
    if not 0 <= r <= 1 or any(type(n) is not int for n in lines):
        raise ValueError("bad input")
    return int((Decimal(sum(lines)) * r).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
