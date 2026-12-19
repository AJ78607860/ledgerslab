"""Agent context: working notes, the result budget and stale reads."""
import json

from runtime import agent as agent_mod
from runtime.agent import Agent, add_note, notes_block
from runtime.providers import Completion


class FakeWS:
    def __init__(self, sizes=None):
        self.files = {"a.py": "x = 1\n", "b.py": "y = 2\n"}
        self.sizes = sizes or {}
        self.edited = False

    def read(self, path, start=1, lines=400):
        return self.files[path] * self.sizes.get(path, 1)

    def write(self, path, content):
        self.files[path], self.edited = content, True
        return f"wrote {path}"

    def replace(self, path, old, new):
        return self.write(path, self.files[path].replace(old, new))

    def list(self, path="."):
        return "\n".join(self.files)

    def search(self, pattern, path="."):
        return ""

    def changed(self):
        return self.edited

    def run(self, command):
        return 0, "1 passed"


class Script:
    name = vendor = model = "fake"

    def __init__(self, actions):
        self.actions, self.seen = actions, []

    def chat(self, system, messages, max_tokens, task):
        self.seen.append(messages)
        action = self.actions[min(len(self.seen) - 1, len(self.actions) - 1)]
        return Completion("fake", "fake", "fake", json.dumps(action), 1, 1, 0.0)


def run(actions, ws=None, steps=10):
    model = Script(actions)
    out = Agent(model, ws or FakeWS(), "pytest", max_steps=steps).run("build", "TASK")
    return out, model


def test_notes_are_kept_and_shown_after_the_newest_result():
    out, model = run([
        {"action": "read", "path": "a.py", "note": "plan: fix a.py then test"},
        {"action": "read", "path": "b.py", "note": "b.py is unrelated"},
        {"action": "write", "path": "a.py", "content": "x = 2\n"},
        {"action": "finish", "summary": "done"},
    ])
    assert out.status == "finished"
    assert out.notes == ["plan: fix a.py then test", "b.py is unrelated"]
    last = model.seen[-1][-1]["content"]
    assert last.endswith(notes_block(out.notes))
    assert model.seen[0] == [{"role": "user", "content": "TASK"}]  # no notes before any result


def test_add_note_trims_dedupes_and_caps():
    notes = []
    for i in range(agent_mod.MAX_NOTES + 3):
        add_note(notes, f"note {i}")
    add_note(notes, "note 5")
    add_note(notes, "   ")
    add_note(notes, None)
    add_note(notes, 42)
    add_note(notes, "x" * 1000 + "\n\n  y")
    assert len(notes) == agent_mod.MAX_NOTES
    assert notes[-2] == "note 5" and notes.count("note 5") == 1
    assert len(notes[-1]) == agent_mod.MAX_NOTE and "\n" not in notes[-1]


def test_results_are_kept_by_budget_not_count():
    turns = [(json.dumps({"action": "list"}), "r" * 100) for _ in range(10)]
    keep = Agent._full_results(turns)
    assert keep == set(range(10))  # many small results all fit

    big = agent_mod.CONTEXT_BUDGET // 2 + 1
    turns = [(json.dumps({"action": "list"}), "r" * big) for _ in range(5)]
    assert Agent._full_results(turns) == {3, 4}  # the newest two are always kept


def test_older_results_beyond_budget_are_elided():
    big = agent_mod.CONTEXT_BUDGET // 2 + 1
    turns = [(json.dumps({"action": "list"}), "r" * big) for _ in range(4)]
    msgs = Agent(Script([]), FakeWS(), "pytest")._render("TASK", turns)
    bodies = [m["content"] for m in msgs if m["role"] == "user"][1:]
    assert "[older result elided]" in bodies[0] and "[older result elided]" in bodies[1]
    assert "elided" not in bodies[2] and "elided" not in bodies[3]


def test_reads_of_a_file_written_later_are_marked_stale():
    turns = [(json.dumps({"action": "read", "path": "a.py"}), "old a"),
             (json.dumps({"action": "read", "path": "b.py"}), "b"),
             (json.dumps({"action": "write", "path": "a.py", "content": "new"}), "wrote a.py"),
             (json.dumps({"action": "read", "path": "a.py"}), "new a")]
    assert Agent._stale_reads(turns) == {0}
    msgs = Agent(Script([]), FakeWS(), "pytest")._render("TASK", turns)
    bodies = [m["content"] for m in msgs if m["role"] == "user"][1:]
    assert "[stale:" in bodies[0]
    assert "stale" not in bodies[1] and "stale" not in bodies[3]


def test_unreadable_assistant_turns_do_not_break_rendering():
    turns = [("not json", "Invalid reply"), ("{}", "x")]
    assert Agent._stale_reads(turns) == set()
    assert len(Agent(Script([]), FakeWS(), "pytest")._render("TASK", turns)) == 5


def test_system_prompt_explains_notes():
    assert '"note"' in Agent(Script([]), FakeWS(), "pytest").system("build")


def test_signed_handover_notes_are_revalidated():
    from runtime.handover import MAX_HANDOVER_NOTE, MAX_HANDOVER_NOTES, handover_notes
    assert handover_notes(None) == [] and handover_notes("a note") == []
    assert handover_notes(["ok", 3, None, "  ", {"x": 1}]) == ["ok"]
    many = [f"n{i}" for i in range(MAX_HANDOVER_NOTES + 5)] + ["x" * 900]
    out = handover_notes(many)
    assert len(out) == MAX_HANDOVER_NOTES and len(out[-1]) == MAX_HANDOVER_NOTE


def test_a_failed_or_refused_edit_leaves_earlier_reads_valid():
    # QA on #132: the agent needs the file view to retry a failed replace.
    read = (json.dumps({"action": "read", "path": "a.py"}), "old a")
    for result in ("Error: old text found 0 times; it must occur exactly once",
                   "Error: refused: AGENTS.md is a protected file",
                   "Unknown or disallowed action 'write' in verify mode."):
        edit = (json.dumps({"action": "replace", "path": "a.py", "old": "x", "new": "y"}), result)
        assert Agent._stale_reads([read, edit]) == set(), result
    done = (json.dumps({"action": "replace", "path": "a.py", "old": "x", "new": "y"}),
            "replaced 1 occurrence\n\n[Steps remaining: 9]")
    assert Agent._stale_reads([read, done]) == {0}


def test_path_spellings_of_one_file_are_one_file():
    turns = [(json.dumps({"action": "read", "path": "./a.py"}), "old a"),
             (json.dumps({"action": "write", "path": "a.py", "content": "new"}), "wrote 3 characters")]
    assert Agent._stale_reads(turns) == {0}
