from html.parser import HTMLParser
from pathlib import Path


def test_classic_tower_metric_methodology_is_collapsed():
    class MethodologyParser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "details" and attrs.get("id") == "metric-methodology":
                sections.append(attrs)

    page = Path(__file__).resolve().parents[1] / "runtime/tower_assets/index.html"
    html = page.read_text(encoding="utf-8")
    sections = []
    MethodologyParser().feed(html)
    assert len(sections) == 1
    assert "open" not in sections[0]
    assert "<summary>How these numbers are computed</summary>" in html
