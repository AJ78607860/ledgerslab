from books.chart import CHART


def test_chart_has_a_bank():
    assert CHART["1000"] == "Bank"
