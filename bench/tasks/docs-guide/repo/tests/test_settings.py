from tool.settings import home


def test_home_override(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOL_HOME", str(tmp_path))
    assert home() == tmp_path
