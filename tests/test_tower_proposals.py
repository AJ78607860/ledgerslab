from pathlib import Path


def test_proposals_panel_renders_overview_fields_and_copies_a_draft():
    assets = Path(__file__).resolve().parents[1] / "runtime/tower_assets"
    html = (assets / "index.html").read_text(encoding="utf-8")
    js = (assets / "tower.js").read_text(encoding="utf-8")

    assert '<h2 id="proposals-title">Proposed tasks</h2>' in html
    assert '<tbody id="proposals">' in html
    for heading in ("Kind", "Issue", "Title", "Reason"):
        assert f'<th scope="col">{heading}</th>' in html
    assert 'fetch("/api/overview"' in js
    assert "renderProposals(overview.proposals ?? [])" in js

    panel = js.split("function renderProposals(", 1)[1].split("async function refreshCohorts", 1)[0]
    assert 'byId("proposals").replaceChildren(' in panel
    assert 'message = "No proposals"' in panel
    assert "evidenceLink(issue, url)" in panel
    assert "proposal.reason.last_heartbeat_at" in panel
    assert 'elem("button", "Copy as issue")' in panel
    assert 'copy.addEventListener("click"' in panel
    assert 'navigator.clipboard.writeText(`${title}\\n\\n' in panel
    assert "${reason}`" in panel
    assert "innerHTML" not in panel
    assert "fetch(" not in panel
