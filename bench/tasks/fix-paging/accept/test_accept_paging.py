import pytest

from ledgerbench.paging import pages


@pytest.mark.parametrize("total,size,expected", [(0, 5, 0), (1, 1, 1), (1, 10, 1), (12, 4, 3),
                                                 (13, 4, 4), (100, 7, 15)])
def test_pages(total, size, expected):
    assert pages(total, size) == expected


@pytest.mark.parametrize("total,size", [(5, 0), (5, -1), (-1, 5)])
def test_invalid(total, size):
    with pytest.raises(ValueError):
        pages(total, size)
