import pytest

from ledgerbench.money import format_gbp


@pytest.mark.parametrize("pence,text", [(0, "£0.00"), (5, "£0.05"), (150, "£1.50"),
                                        (123456, "£1,234.56"), (100000000, "£1,000,000.00"),
                                        (-150, "-£1.50"), (-123456, "-£1,234.56")])
def test_format(pence, text):
    assert format_gbp(pence) == text


@pytest.mark.parametrize("bad", [1.5, "100", None, True])
def test_type(bad):
    with pytest.raises(TypeError):
        format_gbp(bad)
