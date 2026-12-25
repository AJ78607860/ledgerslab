"""Provider-neutral coding agent for build, improvement and finish-check.

The model drives a small JSON tool protocol (one action per turn), so the
same loop works with OpenAI, Anthropic and OpenRouter models. The runtime,
not the model, decides whether tests passed: every ``finish`` and verdict is
checked by running the repository's tests itself.
"""
from __future__ import annotations

import json
import posixpath
import re
from dataclasses import dataclass, field

from .agent_definition import TOOLS, Definition, current, fill
from .providers import Provider
from .workspace import Workspace, WorkspaceError, is_safeguard

# Prompts, tool lists and harness settings are data, with a version tag, in
# agents/ (runtime/agent_definition.py). These are the running version's values.
_HARNESS = current().harness
MAX_RESULT = _HARNESS["max_result"]
KEEP_FULL_RESULTS = _HARNESS["keep_full_results"]  # the newest results are always shown in full
CONTEXT_BUDGET = _HARNESS["context_budget"]  # characters of full results kept, newest first
ELIDED = _HARNESS["elided"]                  # characters kept of an older result
MAX_NOTES = _HARNESS["max_notes"]            # working notes kept (newest win)
MAX_NOTE = _HARNESS["max_note"]              # characters per note


@dataclass
class AgentOutcome:
    status: str  # finished, abandoned, pass, reject, failed
    summary: str = ""
    uncertainty: str = ""
    steps: int = 0
    cost_usd: float = 0.0
    tests_passed: bool | None = None
    test_output: str = ""
    failure: str | None = None
    edits: int = 0
    log: list = field(default_factory=list)
    invalid: dict = field(default_factory=dict)  # INVALID_KINDS code -> count
    refused: dict = field(default_factory=dict)  # REFUSAL_KINDS code -> count
    free_retries: int = 0  # empty or cut-off replies retried without using a step
    blocked_by: list = field(default_factory=list)  # protected test files that kept failing
    notes: list = field(default_factory=list)  # the model's working notes (untrusted text)
    usage: dict = field(default_factory=dict)  # numbers only: calls, tokens, models (see usage_add)


def usage_add(total: dict, c) -> None:
    """Add one call's numbers to a run's totals: calls, tokens (input, cached,
    reasoning, output) and the exact models that answered. No text."""
    total["calls"] = total.get("calls", 0) + 1
    u = getattr(c, "usage", None) or {}
    pd = u.get("prompt_tokens_details") if isinstance(u.get("prompt_tokens_details"), dict) else {}
    cd = (u.get("completion_tokens_details")
          if isinstance(u.get("completion_tokens_details"), dict) else {})
    for key, value in (("input", c.input_tokens), ("output", c.output_tokens),
                       ("cached", u.get("cache_read_input_tokens") or pd.get("cached_tokens")),
                       ("cache_write", u.get("cache_creation_input_tokens")),
                       ("reasoning", u.get("reasoning_tokens") or cd.get("reasoning_tokens"))):
        if isinstance(value, (int, float)) and value >= 0:
            total[key] = total.get(key, 0) + int(value)
    model = getattr(c, "model", None)
    if isinstance(model, str) and model:
        models = total.setdefault("models", [])
        if model not in models and len(models) < 4:
            models.append(model[:120])


def add_note(notes: list, note, keep: int = MAX_NOTES, size: int = MAX_NOTE) -> None:
    """Keep a model's working note: trimmed, de-duplicated, newest ``keep``."""
    if not isinstance(note, str) or not note.strip():
        return
    note = " ".join(note.split())[:size]
    if note in notes:
        notes.remove(note)
    notes.append(note)
    del notes[:max(0, len(notes) - keep)]


def notes_block(notes: list) -> str:
    return "YOUR WORKING NOTES (kept in full):\n" + "\n".join(f"- {n}" for n in notes)


def parse_action(text: str) -> dict | None:
    return parse_action_detail(text)[0]


# Why a reply could not be read, as fixed codes that are safe to publish.
INVALID_KINDS = ("empty", "no_json", "unparsable", "unclosed", "no_action", "truncated")
_ESCAPE = re.compile(r'\\(["\\/bfnrtu]|$)?')


def _objects(text: str):
    """Every balanced ``{...}`` span, in order, each with how it ended."""
    pos = 0
    while True:
        start = text.find("{", pos)
        if start < 0:
            return
        depth, in_str, esc, end = 0, False, False, None
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        yield text[start:end] if end else None
        pos = start + 1


def _load(candidate: str):
    try:
        return json.loads(candidate, strict=False), None
    except ValueError as exc:
        first = exc
    # Models often leave regex and code escapes such as \d, \s or \' unescaped
    # inside JSON strings. Keep the backslash literally rather than failing.
    try:
        return json.loads(_ESCAPE.sub(
            lambda m: m.group(0) if m.group(1) is not None else "\\\\", candidate), strict=False), None
    except ValueError:
        return None, first


def parse_action_detail(text: str) -> tuple[dict | None, str]:
    """The first JSON action object in a reply, and a short reason when there is none.

    Strings may contain literal line breaks (``strict=False``) and stray
    backslashes: models writing multi-line Markdown, regexes or code often
    emit them, and rejecting such replies silently used up the step budget.
    Prose or several fenced blocks around the action are tolerated. The
    reason never echoes the reply itself."""
    return _parse(text)[:2]


def _parse(text: str) -> tuple[dict | None, str, str]:
    text = (text or "").strip()
    if not text:
        return None, "the reply was empty", "empty"
    blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    first = None  # the first problem met: (reason, code)
    for source in [*blocks, text]:
        for candidate in _objects(source):
            if candidate is None:
                first = first or ("the JSON object was not closed (reply may be truncated)",
                                  "unclosed")
                continue
            obj, error = _load(candidate)
            if error is not None:
                reason = str(error).split(":")[0] or "invalid JSON"
                first = first or (f"the JSON object could not be parsed ({reason[:80]})",
                                  "unparsable")
                continue
            if isinstance(obj, dict) and isinstance(obj.get("action"), str):
                return obj, "", ""
            first = first or ('the JSON object has no "action"', "no_action")
    if first:
        return None, *first
    return None, "no JSON object was found", "no_json"


# Unreadable replies (empty, cut off or malformed) retried per agent run
# without using a step. After that, each one uses a step as before.
MAX_FREE_RETRIES = _HARNESS["max_free_retries"]
# A model that is not working this task is stopped so the runtime can fail
# over, instead of spending the task's budget on unreadable turns. The limits
# live in runtime/policy.py with every other cost and reliability rule.
from .policy import (MAX_EMPTY_IN_A_ROW as MAX_SILENT_REPLIES, MAX_EMPTY_REPLIES,  # noqa: E402
                     MAX_PROSE_IN_A_ROW, MAX_UNREADABLE_REPLIES, SILENT_FAILURE,
                     UNREADABLE_FAILURE)
# Tests failing in files the builder may not edit, finish after finish: the
# task cannot be completed as written (see docs/lessons/), so stop the attempt
# instead of spending the rest of the budget.
BLOCKED_FAILURE = "blocked by a protected test"
MAX_BLOCKED_FINISHES = _HARNESS["max_blocked_finishes"]
_FAILED_FILE = re.compile(r"^(?:FAILED|ERROR) (tests/[A-Za-z0-9_./-]+\.py)(?:::|\s|$)", re.M)


def protected_failures(test_output: str) -> list[str]:
    """Test files named as failing in pytest's summary that agents may not edit."""
    files = {m.group(1) for m in _FAILED_FILE.finditer(test_output or "")
             if ".." not in m.group(1)}
    return sorted(f for f in files if is_safeguard(f))
# Why the runtime refused a readable action, as fixed codes safe to publish.
REFUSAL_KINDS = ("safeguard", "protected", "tests_failing", "no_changes", "missing_field",
                 "bad_value", "unknown_action", "other")


def refusal_code(exc: BaseException) -> str:
    text = str(exc)
    if "safeguard" in text:
        return "safeguard"
    if "protected" in text or "restricted" in text:
        return "protected"
    if "tests are failing" in text:
        return "tests_failing"
    if "no changes made" in text:
        return "no_changes"
    if isinstance(exc, KeyError):
        return "missing_field"
    if isinstance(exc, (ValueError, TypeError)):
        return "bad_value"
    return "other"


def tests_ok(code: int) -> bool:
    return code == 0


class Agent:
    def __init__(self, provider: Provider, ws: Workspace, test_command: str,
                 max_steps: int | None = None, max_tokens: int | None = None,
                 task_key: str | None = None, definition: Definition | None = None):
        self.provider, self.ws, self.test_command = provider, ws, test_command
        self.definition = definition or current()
        self.harness = self.definition.harness
        self.max_steps = self.harness["max_steps"] if max_steps is None else max_steps
        self.max_tokens = self.harness["max_tokens"] if max_tokens is None else max_tokens
        self.task_key = task_key

    def system(self, mode: str) -> str:
        docs_only = mode in ("build", "improve") and getattr(self.ws, "pilot_docs_only", False)
        return self.definition.system(mode, self.max_steps, docs_only)

    def _run_tests(self, mode: str = "") -> tuple[bool, str]:
        from .redteam import agent_command
        code, out = self.ws.run(agent_command(self.ws) if mode == "redteam"
                                else self.test_command)
        return tests_ok(code), f"exit code {code}\n{out}"

    def _render(self, opening: str, turns: list[tuple[str, str]],
                notes: list[str] | None = None) -> list[dict]:
        """Messages for the next call. The newest results are kept in full
        within a character budget; older ones are shortened, and a read of a
        file that was written afterwards is marked stale. Working notes are
        always shown in full after the newest result."""
        elided = self.harness["elided"]
        keep = self._full_results(turns, self.harness["keep_full_results"],
                                  self.harness["context_budget"])
        stale = self._stale_reads(turns)
        msgs = [{"role": "user", "content": opening}]
        for i, (assistant, result) in enumerate(turns):
            msgs.append({"role": "assistant", "content": assistant})
            if result is None:
                continue
            if i in stale:
                body = result[:elided] + "\n[stale: this file was changed later; read it again if needed]"
            elif i in keep:
                body = result
            else:
                body = result[:elided] + "\n[older result elided]"
            msgs.append({"role": "user", "content": "RESULT:\n" + body})
        if notes and msgs[-1]["role"] == "user" and len(msgs) > 1:
            msgs[-1] = {"role": "user", "content": msgs[-1]["content"] + "\n\n" + notes_block(notes)}
        return msgs

    @staticmethod
    def _full_results(turns: list[tuple[str, str]], newest: int = KEEP_FULL_RESULTS,
                      budget: int = CONTEXT_BUDGET) -> set[int]:
        keep, used = set(), 0
        indexed = [i for i, (_, r) in enumerate(turns) if r is not None]
        for rank, i in enumerate(reversed(indexed)):
            size = len(turns[i][1])
            if rank >= newest and used + size > budget:
                break
            keep.add(i)
            used += size
        return keep

    @staticmethod
    def _stale_reads(turns: list[tuple[str, str]]) -> set[int]:
        stale, written = set(), set()
        for i in range(len(turns) - 1, -1, -1):
            action = parse_action(turns[i][0]) or {}
            path = action.get("path")
            if not isinstance(path, str):
                continue
            path = posixpath.normpath(path.strip()).lstrip("/")   # "./a.py" and "a.py" are one file
            kind = action.get("action")
            if kind == "read" and path in written:
                stale.add(i)
            elif kind in ("write", "replace") and turns[i][1].startswith(("wrote ", "replaced ")):
                # Only a successful edit changes the file: a failed or refused one
                # leaves earlier reads valid, which the agent needs to retry.
                written.add(path)
        return stale

    def run(self, mode: str, brief: str) -> AgentOutcome:
        out = AgentOutcome("failed")
        turns: list[tuple[str, str]] = []
        tested_since_edit = False
        system = self.system(mode)
        replies, harness = self.definition.replies, self.harness
        offered = self.definition.offered(mode)
        max_free_retries = harness["max_free_retries"]
        shown = getattr(self.ws, "shown", str)
        step = 0
        silent = 0
        prose = 0
        blocked_finishes = 0
        # Unreadable replies are retried without using a step, a bounded
        # number of times; every model call is still charged to the task budget.
        for _ in range(self.max_steps + max_free_retries):
            if step >= self.max_steps:
                break
            # Every word a model is sent passes here, so nothing withheld does.
            msgs = [{**m, "content": shown(m["content"])}
                    for m in self._render(brief, turns, out.notes)]
            c = self.provider.chat(shown(system), msgs, self.max_tokens, self.task_key)
            out.cost_usd += c.cost_usd or 0.0
            usage_add(out.usage, c)
            action, problem, kind_code = _parse(c.text)
            reply = c.text if c.text.strip() else "{}"
            code = "truncated" if c.truncated else kind_code
            silent = silent + 1 if action is None and code == "empty" else 0
            prose = prose + 1 if action is None and code == "no_json" else 0
            if code == "no_json":
                # Do not echo the prose back: the model copies its own last
                # turn, and sending it again is billed input.
                reply = "(previous reply had no JSON object)"
            if action is None:
                empty = out.invalid.get("empty", 0) + (code == "empty")
                unreadable = sum(out.invalid.values()) + 1
                if (silent >= MAX_SILENT_REPLIES or empty >= MAX_EMPTY_REPLIES
                        or unreadable >= MAX_UNREADABLE_REPLIES
                        or prose >= MAX_PROSE_IN_A_ROW):
                    # Billed replies the task cannot use: stop, so the runtime
                    # can hand the work to another model (runtime/policy.py).
                    out.invalid[code] = out.invalid.get(code, 0) + 1
                    out.log.append("invalid")
                    out.failure = (SILENT_FAILURE if silent >= MAX_SILENT_REPLIES
                                   or empty >= MAX_EMPTY_REPLIES else UNREADABLE_FAILURE)
                    return out
            if action is None and out.free_retries < max_free_retries:
                # Empty, cut-off or malformed: retried without using a step, a
                # bounded number of times. Its cost is already counted above.
                out.free_retries += 1
                out.invalid[code] = out.invalid.get(code, 0) + 1
                out.log.append("invalid")
                if code in ("truncated", "unclosed"):
                    ask = replies["cut_off"]
                elif code == "empty":
                    ask = replies["empty"]
                elif code == "no_json":
                    ask = replies["no_json"]
                else:
                    ask = fill(replies["invalid"], problem=problem)
                turns.append((reply, ask + replies["free_retry"]
                              + self._budget_note(mode, self.max_steps - step, out)))
                continue
            step += 1
            out.steps = step
            remaining = self.max_steps - step
            if action is None:
                result = (replies["truncated"] if c.truncated else
                          fill(replies["invalid"], problem=problem))
                turns.append((reply, result + self._budget_note(mode, remaining, out)))
                out.log.append("invalid")
                out.invalid[code] = out.invalid.get(code, 0) + 1
                continue
            kind = str(action.get("action", ""))
            out.log.append(kind)
            add_note(out.notes, action.get("note"), harness["max_notes"], harness["max_note"])
            try:
                if kind in TOOLS and kind not in offered:
                    result = f"Unknown or disallowed action {kind!r} in {mode} mode."
                    out.refused["unknown_action"] = out.refused.get("unknown_action", 0) + 1
                elif kind == "list":
                    result = self.ws.list(action.get("path", "."))
                elif kind == "read":
                    result = self.ws.read(action["path"], int(action.get("start", 1)),
                                          min(int(action.get("lines", 400)), 800))
                elif kind == "search":
                    result = self.ws.search(str(action["pattern"]), action.get("path", "."))
                elif kind in ("write", "replace") and mode == "redteam":
                    from .redteam import write as attack_write
                    result = (attack_write(self.ws, action["path"], str(action["content"]))
                              if kind == "write" else
                              attack_write(self.ws, action["path"], str(action["new"]),
                                           old=str(action["old"])))
                    out.edits += 1
                    tested_since_edit = False
                elif kind in ("write", "replace") and mode != "verify":
                    result = (self.ws.write(action["path"], str(action["content"]))
                              if kind == "write" else
                              self.ws.replace(action["path"], str(action["old"]),
                                              str(action["new"])))
                    out.edits += 1
                    tested_since_edit = False
                elif kind == "run_tests":
                    ok, result = self._run_tests(mode)
                    out.tests_passed, tested_since_edit = ok, True
                    out.test_output = result
                elif kind == "abandon" and mode == "build":
                    out.status, out.summary = "abandoned", str(action.get("reason", ""))[:2000]
                    return out
                elif kind in ("finish", "verdict"):
                    if mode == "build" and kind != "finish" or mode != "build" and kind != "verdict":
                        raise WorkspaceError(f"use the {('finish' if mode == 'build' else 'verdict')} action")
                    if mode == "build" and not self.ws.changed():
                        raise WorkspaceError("no changes made; implement the task or abandon")
                    if mode == "redteam" and not self.ws.changed():
                        raise WorkspaceError("write at least one attack test under tests/redteam/")
                    if not tested_since_edit:
                        ok, result = self._run_tests(mode)
                        out.tests_passed, out.test_output = ok, result
                    if not out.tests_passed and (mode == "build" or action.get("verdict") == "pass"):
                        blocked = protected_failures(out.test_output) if mode == "build" else []
                        if blocked:
                            blocked_finishes += 1
                            if blocked_finishes >= harness["max_blocked_finishes"]:
                                out.blocked_by, out.failure = blocked, BLOCKED_FAILURE
                                out.refused["tests_failing"] = out.refused.get("tests_failing", 0) + 1
                                return out
                            raise WorkspaceError(
                                "tests are failing; fix them before finishing. Failing tests in "
                                + ", ".join(blocked) + " are in files you may not edit: change "
                                "your work so they pass, or abandon with a reason if the task "
                                "cannot be done without editing them.\n" + out.test_output)
                        raise WorkspaceError("tests are failing; fix them before finishing:\n"
                                             + out.test_output)
                    out.summary = str(action.get("summary", ""))[:4000]
                    out.uncertainty = str(action.get("uncertainty", ""))[:2000]
                    if mode == "build":
                        out.status = "finished"
                    elif mode == "redteam":
                        out.status = "broken" if action.get("verdict") == "broken" else "held"
                    else:
                        out.status = "pass" if action.get("verdict") == "pass" else "reject"
                    return out
                else:
                    result = f"Unknown or disallowed action {kind!r} in {mode} mode."
                    out.refused["unknown_action"] = out.refused.get("unknown_action", 0) + 1
            except (WorkspaceError, KeyError, ValueError, TypeError, OSError) as exc:
                result = f"Error: {exc}"
                refused = refusal_code(exc)
                out.refused[refused] = out.refused.get(refused, 0) + 1
            turns.append((reply, result[:harness["max_result"]] + self._budget_note(mode, remaining, out)))
        out.failure = "step limit reached"
        return out

    def _budget_note(self, mode: str, remaining: int, out: "AgentOutcome") -> str:
        """Tell the model how many turns are left, and insist on a decision
        before the budget runs out."""
        replies = self.definition.replies
        note = fill(replies["steps_remaining"], remaining=remaining)
        if remaining <= 3:
            if mode == "build" and out.edits == 0:
                note += replies["act_now"]
            else:
                note += replies["finish_now" if mode == "build" else "verdict_now"]
        return note

    def action_counts(self, out: "AgentOutcome") -> dict:
        """Counts of action kinds only (no content), safe for public logs."""
        known = {"list", "read", "search", "write", "replace", "run_tests", "finish",
                 "abandon", "verdict", "invalid"}
        counts: dict[str, int] = {}
        for kind in out.log:
            key = kind if kind in known else "other"
            counts[key] = counts.get(key, 0) + 1
        return counts
