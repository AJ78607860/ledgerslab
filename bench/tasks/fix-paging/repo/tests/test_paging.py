from ledgerbench.paging import pages


def test_full_pages():
    assert pages(10, 5) == 2


def test_partly_full_last_page():
    assert pages(11, 5) == 3
