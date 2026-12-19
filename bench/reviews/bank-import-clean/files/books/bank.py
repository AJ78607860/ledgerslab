"""Bank statement import."""
import csv
import datetime as dt
import re

HEADER = ["Date", "Description", "Amount"]
AMOUNT = re.compile(r"(-)?£?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?")


def _pence(raw: str) -> int:
    text, negative = raw.strip(), False
    if text.startswith("(") and text.endswith(")"):
        negative, text = True, text[1:-1].strip()
    match = AMOUNT.fullmatch(text)
    if not match or (match.group(1) and negative):
        raise ValueError(raw)
    pence = int(match.group(2).replace(",", "")) * 100 + int((match.group(3) or "0").ljust(2, "0"))
    return -pence if negative or match.group(1) else pence


def parse_statement(text: str):
    lines = text.splitlines()
    if not lines or [h.strip() for h in next(csv.reader([lines[0]]))] != HEADER:
        raise ValueError("expected the header Date,Description,Amount")
    rows, errors, seen = [], [], set()
    for number, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        fields = next(csv.reader([line]))
        if len(fields) != 3:
            errors.append(number)
            continue
        try:
            date = dt.datetime.strptime(fields[0].strip(), "%d/%m/%Y").date()
            pence = _pence(fields[2])
        except ValueError:
            errors.append(number)
            continue
        key = (date, fields[1].strip(), pence)
        if key not in seen:
            seen.add(key)
            rows.append({"date": date, "description": key[1], "pence": pence})
    return rows, errors
