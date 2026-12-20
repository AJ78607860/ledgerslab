from ledgerbench.money import add


def test_add():
    assert add(150, 25) == 175
