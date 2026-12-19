import pytest

from tool.config import ConfigError, parse


def test_parse():
    text = '''# settings
name = Ledger's Lab
  port=8080   # trailing comment
motto = "keep # this"
greeting = "  spaced  "

empty =
'''
    assert parse(text) == {"name": "Ledger's Lab", "port": "8080", "motto": "keep # this",
                           "greeting": "  spaced  ", "empty": ""}


def test_hash_inside_unquoted_word_is_kept():
    assert parse("colour = blue#2\n") == {"colour": "blue#2"}


@pytest.mark.parametrize("text,line", [
    ("a = 1\na = 2\n", 2),
    ("a = 1\n\nnot a pair\n", 3),
    ("1a = x\n", 1),
    ("a b = x\n", 1),
    ('a = "unclosed\n', 1),
    ('a = "x" trailing\n', 1),
    (" = x\n", 1),
])
def test_errors(text, line):
    with pytest.raises(ConfigError) as err:
        parse(text)
    assert str(err.value).startswith(f"line {line}:")


def test_empty():
    assert parse("") == {} and parse("\n# only a comment\n") == {}
