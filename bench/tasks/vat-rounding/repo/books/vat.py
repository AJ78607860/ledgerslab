def invoice_vat(lines: list[int], rate: str) -> int:
    """VAT in pence for an invoice whose lines have these net amounts (pence)."""
    return round(sum(lines) * float(rate))
