"""The repository moved to LedgersLabAI on 24 Dec 2026. From then every paid
pilot run was refused ("restricted to Ledger's Lab") because the gate only
knew the old name."""
import inspect

from runtime import __main__ as cli


def test_both_names_are_ledgers_lab_and_nothing_else_is():
    for name in ("LedgersLabAI/ledgerslab", "ledgerslabai/ledgerslab", "AJ78607860/ledgerslab"):
        assert cli.is_ledgerslab(name), name
    for name in ("someone/ledgerslab", "LedgersLabAI/Caliber", "Caliber-AI-Work/Caliber", "", None):
        assert not cli.is_ledgerslab(name), name


def test_the_pilot_uses_the_gate():
    src = inspect.getsource(cli.cmd_dispatch)
    assert "is_ledgerslab(project.repository)" in src and "aj78607860/ledgerslab" not in src.lower()


def test_defaults_name_the_new_home():
    import runtime.control as control
    assert "LedgersLabAI/ledgerslab" in inspect.getsource(control)
    assert "AJ78607860" not in inspect.getsource(control)
