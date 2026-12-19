import books.bank


def test_module_exists():
    assert hasattr(books.bank, "parse_statement")
