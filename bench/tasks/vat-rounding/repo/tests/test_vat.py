from books.vat import invoice_vat


def test_simple_invoice():
    assert invoice_vat([1000, 2000], "0.20") == 600


def test_zero_rate():
    assert invoice_vat([999], "0") == 0
