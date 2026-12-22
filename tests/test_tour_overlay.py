"""The first-visit tour is a dialog over a full page, so its card must be solid.

The card also carries the shared ``glass`` class, and a later ``.glass`` rule
gives every glass panel a see-through background. Unless the tour's own rule
outranks it, the page's text shows through the tour's text (seen on
app.ledgerslab.ai, 21 December 2026).
"""
import re
from pathlib import Path

CSS = (Path(__file__).resolve().parents[1] / "runtime" / "tower_assets" / "jarvis.css").read_text(encoding="utf-8")
JS = (Path(__file__).resolve().parents[1] / "runtime" / "tower_assets" / "jarvis.js").read_text(encoding="utf-8")
RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")


def rules():
    return [(sel.strip(), body) for sel, body in RULE.findall(re.sub(r"/\*.*?\*/", "", CSS, flags=re.S))]


def specificity(selector):
    return (selector.count("#"), len(re.findall(r"\.[\w-]+|\[[^\]]+\]|:(?!:)[\w-]+", selector)))


def test_tour_card_background_outranks_the_glass_rule():
    assert 'class: "tour-card glass"' in JS  # the card really does carry both classes
    card = [(s, b) for s, b in rules() if ".tour-card" in s and re.search(r"\bbackground\s*:", b)]
    assert len(card) == 1, card
    selector, body = card[0]
    assert re.search(r"\bbackground\s*:\s*var\(--glass-strong\)", body)
    glass = [part.strip() for s, b in rules() if re.search(r"\bbackground\s*:", b)
             for part in s.split(",") if re.fullmatch(r"\.glass", part.strip())]
    assert glass, "expected the shared .glass background rule"
    assert all(specificity(selector) > specificity(g) for g in glass)


def test_tour_card_colour_is_opaque_in_every_theme():
    values = re.findall(r"--glass-strong\s*:\s*([^;]+);", CSS)
    assert len(values) >= 3  # dark, light, and light by system preference
    assert all(re.fullmatch(r"#[0-9A-Fa-f]{6}", v.strip()) for v in values), values


def test_tour_scrim_dims_the_page_behind_it():
    body = next(b for s, b in rules() if s == ".tour")
    alpha = float(re.search(r"background\s*:\s*rgba\([^)]*,\s*([\d.]+)\)", body).group(1))
    assert alpha >= 0.5
