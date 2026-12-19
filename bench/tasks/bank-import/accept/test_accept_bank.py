import datetime as dt
import inspect

import pytest

import books.bank
from books.bank import parse_statement

STATEMENT = """Date,Description,Amount
01/12/2026,Opening deposit,"£1,234.56"
02/12/2026,  Coffee  ,(3.50)

03/12/2026,"Smith, Jones & Co",-250.00
31/02/2026,Impossible date,10.00
04/12/2026,Bad amount,12.3.4
04/12/2026,Too,many,fields
02/12/2026,Coffee,(3.50)
05/12/2026,Refund,0.99
"""


def test_statement():
    rows, errors = parse_statement(STATEMENT)
    assert rows == [
        {"date": dt.date(2026, 12, 1), "description": "Opening deposit", "pence": 123456},
        {"date": dt.date(2026, 12, 2), "description": "Coffee", "pence": -350},
        {"date": dt.date(2026, 12, 3), "description": "Smith, Jones & Co", "pence": -25000},
        {"date": dt.date(2026, 12, 5), "description": "Refund", "pence": 99},
    ]
    assert errors == [6, 7, 8]


@pytest.mark.parametrize("amount,pence", [("0.01", 1), ("£12", 1200), ("1,000,000.00", 100000000),
                                          ("(1,000.10)", -100010), ("-0.50", -50)])
def test_amounts(amount, pence):
    rows, errors = parse_statement(f'Date,Description,Amount\n01/01/2026,x,"{amount}"\n')
    assert errors == [] and rows[0]["pence"] == pence


@pytest.mark.parametrize("amount", ["", "abc", "1.234", "£", "()"])
def test_bad_amounts(amount):
    rows, errors = parse_statement(f'Date,Description,Amount\n01/01/2026,x,"{amount}"\n')
    assert rows == [] and errors == [2]


@pytest.mark.parametrize("text", ["", "Amount,Date,Description\n01/01/2026,x,1.00\n",
                                  "01/01/2026,x,1.00\n"])
def test_header_required(text):
    with pytest.raises(ValueError):
        parse_statement(text)


def test_no_floats_for_money():
    assert "float(" not in inspect.getsource(books.bank)
