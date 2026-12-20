import pytest

from books.vat import invoice_vat


@pytest.mark.parametrize("lines,rate,vat", [
    ([1000, 2000], "0.20", 600),
    ([1], "0.20", 0),                 # 0.2p -> 0
    ([13], "0.20", 3),                # 2.6p -> 3
    ([25], "0.10", 3),                # 2.5p -> 3 (half away from zero)
    ([25, 25], "0.10", 6),            # per line 3 + 3, not 5 on the total
    ([-25], "0.10", -3),              # credit note: -2.5p -> -3
    ([105, 105], "0.05", 10),         # 5.25p -> 5p per line
    ([999_999_999], "0.20", 200_000_000),
    ([33, 33, 34], "0.175", 18),
])
def test_line_rounding(lines, rate, vat):
    expected = sum(_line(n, rate) for n in lines)
    assert expected == vat
    assert invoice_vat(lines, rate) == vat


def _line(net, rate):
    from decimal import ROUND_HALF_UP, Decimal
    return int((Decimal(net) * Decimal(rate)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


@pytest.mark.parametrize("lines,rate", [([100], "1.5"), ([100], "-0.1"), ([1.5], "0.2"),
                                        (["100"], "0.2"), ([True], "0.2")])
def test_invalid(lines, rate):
    with pytest.raises(ValueError):
        invoice_vat(lines, rate)


def test_no_floats_for_money():
    import inspect

    import books.vat
    assert "float(" not in inspect.getsource(books.vat)
