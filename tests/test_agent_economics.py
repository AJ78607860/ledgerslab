"""Phase one of the agent economics strategy: policy, measurement, caching,
reasoning caps, early failover, budget shares and the report. Synthetic data;
the numbers mirror the 19 December 2026 runs of #128-#130."""
import base64
import hashlib
import hmac
import json

import pytest

from runtime import policy
from runtime.agent import Agent, SILENT_FAILURE, UNREADABLE_FAILURE, usage_add
from runtime.budget import Budget
from runtime.economics import read_records, summarise
from runtime.github_app import AppAuthError
from runtime.handover import Handover, canonical
from runtime.live_pilot import _limit_task, stage_numbers
from runtime.providers import Completion, OpenRouterProvider
from runtime.store import Store
from tests.test_agent_context import FakeWS
from tests.test_providers import KEY, OPENAI_OK, budget


# -- policy -------------------------------------------------------------------

def test_later_stages_keep_their_share_of_the_budget():
    assert policy.later_reserve("ready", 10.0) == 3.0        # review, red team, verify: 10% each
    assert policy.later_reserve("review:1", 10.0) == 2.0
    assert policy.later_reserve("redteam", 10.0) == 1.0
    assert policy.later_reserve("review:2", 10.0) == 0.0
    assert policy.later_reserve("unknown", 10.0) == 0.0 and policy.later_reserve("ready", 0) == 0.0


def test_broken_model_reasons():
    assert policy.broken_model("the model kept sending empty replies; 17 unreadable replies")
    assert policy.broken_model(UNREADABLE_FAILURE)
    assert not policy.broken_model("step limit reached") and not policy.broken_model(None)


def test_reasoning_cap_vendors():
    assert policy.reasoning_cap("google", 16000, env={}) == 8000
    assert policy.reasoning_cap("openai", 16000, env={}) is None
    assert policy.reasoning_cap("openai", 16000, env={"LEDGERSLAB_REASONING_CAP_VENDORS":
                                                     "openai, google"}) == 8000
    assert policy.reasoning_cap("google", 16000,
                                env={"LEDGERSLAB_REASONING_CAP_VENDORS": "none"}) is None


# -- the agent stops a model that is not working ---------------------------------

class Raw:
    """Replies exactly these texts, then repeats the last."""
    name = vendor = model = "fake"

    def __init__(self, texts, usage=None):
        self.texts, self.calls, self.usage = list(texts), 0, usage or {}

    def chat(self, system, messages, max_tokens, task):
        text = self.texts[min(self.calls, len(self.texts) - 1)]
        self.calls += 1
        return Completion("fake", "fake", "vendor/model-x", text, 100, 10, 0.01,
                          usage=dict(self.usage))


def test_scattered_empty_replies_stop_the_run():
    """#128: 17-21 empty replies mixed with real ones never tripped the
    four-in-a-row limit. The total now stops the run."""
    look = json.dumps({"action": "list", "path": "."})
    model = Raw(["", look] * 20)
    out = Agent(model, FakeWS(), "pytest", max_steps=40).run("build", "TASK")
    assert out.failure == SILENT_FAILURE and out.status == "failed"
    assert out.invalid["empty"] == policy.MAX_EMPTY_REPLIES
    assert model.calls == 2 * policy.MAX_EMPTY_REPLIES - 1


def test_prose_only_replies_stop_after_three_in_a_row():
    """#222: a model answering in prose (no JSON at all) burned the budget for
    up to ten billed replies. Three in a row now stop the run so another
    vendor takes over."""
    model = Raw(["I'll start by looking at the repository layout."])
    out = Agent(model, FakeWS(), "pytest", max_steps=40).run("build", "TASK")
    assert out.failure == UNREADABLE_FAILURE and out.status == "failed"
    assert out.invalid["no_json"] == policy.MAX_PROSE_IN_A_ROW == 3
    assert model.calls == 3


class Spy(Raw):
    def chat(self, system, messages, max_tokens, task):
        self.seen = messages
        return super().chat(system, messages, max_tokens, task)


def test_a_prose_reply_is_not_sent_back_and_the_ask_is_explicit():
    secret_prose = "Let me think about this carefully before acting."
    finish = json.dumps({"action": "finish", "summary": "x"})
    model = Spy([secret_prose, finish])
    Agent(model, FakeWS(), "pytest", max_steps=40).run("build", "TASK")
    sent = json.dumps(model.seen)
    assert secret_prose not in sent
    assert "prose with no JSON object" in sent and "starting with {" in sent


def test_prose_mixed_with_actions_does_not_stop_the_run():
    look = json.dumps({"action": "list", "path": "."})
    model = Raw(["thinking...", "still thinking", look] * 4
                + [json.dumps({"action": "finish", "summary": "x"})])
    out = Agent(model, FakeWS(), "pytest", max_steps=40).run("build", "TASK")
    assert out.failure != UNREADABLE_FAILURE


def test_a_run_adds_up_its_tokens_and_models():
    model = Raw([json.dumps({"action": "finish", "summary": "x"})],
                usage={"prompt_tokens_details": {"cached_tokens": 60},
                       "completion_tokens_details": {"reasoning_tokens": 7}})
    total = {}
    usage_add(total, model.chat("", [], 1, None))
    usage_add(total, model.chat("", [], 1, None))
    assert total == {"calls": 2, "input": 200, "output": 20, "cached": 120, "reasoning": 14,
                     "models": ["vendor/model-x"]}
    anthropic = Completion("a", "anthropic", "claude", "", 50, 5, 0.0,
                           usage={"cache_read_input_tokens": 40, "cache_creation_input_tokens": 9})
    usage_add(total, anthropic)
    assert total["cached"] == 160 and total["cache_write"] == 9 and total["models"][-1] == "claude"


def test_stage_numbers_are_numbers_and_model_ids_only():
    class O:
        usage = {"calls": 3, "input": 900, "output": 30, "cached": 600, "reasoning": 12,
                 "models": ["google/gemini-x", "bad model <script>"]}
        steps, invalid = 2, {"empty": 1, "no_json": 2}
    assert stage_numbers(O()) == {"econ": {"calls": 3, "input": 900, "output": 30,
                                           "cached": 600, "reasoning": 12,
                                           "models": ["google/gemini-x"], "steps": 2,
                                           "unreadable": 3}}
    assert stage_numbers(None) == {}


# -- providers: caching and reasoning --------------------------------------------

class Capture:
    def __init__(self):
        self.payloads = []

    def __call__(self, method, url, headers, body, timeout):
        self.payloads.append(json.loads(body))
        return 200, json.dumps(OPENAI_OK).encode()


TWO_TURNS = [{"role": "user", "content": "brief"}, {"role": "assistant", "content": "{}"},
             {"role": "user", "content": "RESULT: ok"}]


def test_openrouter_marks_anthropic_prompts_for_the_cache(monkeypatch):
    monkeypatch.delenv("LEDGERSLAB_REASONING_CAP_VENDORS", raising=False)
    t = Capture()
    OpenRouterProvider("anthropic/claude-opus-5-5", budget(policy=None), api_key=KEY,
                       transport=t).chat("sys", TWO_TURNS, 64)
    msgs = t.payloads[0]["messages"]
    assert msgs[0]["content"] == [{"type": "text", "text": "sys",
                                   "cache_control": {"type": "ephemeral"}}]
    assert msgs[1] == {"role": "user", "content": "brief"}          # earlier turns unchanged
    assert msgs[-1]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert "reasoning" not in t.payloads[0]
    assert TWO_TURNS[-1]["content"] == "RESULT: ok"                  # the caller's copy untouched


def test_openrouter_caps_reasoning_for_google_only(monkeypatch):
    monkeypatch.delenv("LEDGERSLAB_REASONING_CAP_VENDORS", raising=False)
    t = Capture()
    OpenRouterProvider("google/gemini-3.6-pro", budget(policy=None), api_key=KEY,
                       transport=t).chat("sys", TWO_TURNS, 16000)
    OpenRouterProvider("openai/gpt-6", budget(policy=None), api_key=KEY, transport=t).chat("sys", TWO_TURNS, 16000)
    assert t.payloads[0]["reasoning"] == {"max_tokens": 8000}
    assert t.payloads[0]["messages"][0] == {"role": "system", "content": "sys"}
    assert "reasoning" not in t.payloads[1]


# -- the build fails over as soon as its model stops working ----------------------

START = {"action": "start", "stage": "ready", "head": None, "attempt": 1,
         "vendor": "google", "peer": "peer-google"}


def test_a_broken_model_stalls_the_build_after_one_attempt():
    failed = {**START, "action": "failed", "usd": 1.77,
              "reason": "the model kept sending empty replies; 17 unreadable replies"}
    h = Handover([START, failed])
    assert h.stalled and h.can_failover() and h.failed_vendor == "google"
    ordinary = {**failed, "reason": "step limit reached"}
    h = Handover([START, ordinary])
    assert not h.stalled                                  # other failures keep three attempts
    second = {**START, "attempt": 2}
    assert not Handover([START, ordinary, second, {**ordinary, "attempt": 2}]).stalled


def test_the_build_cannot_spend_the_later_stages_share():
    b = Budget(Store(), None, enabled=True, env={})
    _limit_task(b, "ledger/core#7", 10.0, 0.0, "ready")
    assert b.policy.per_task_usd == 7.0
    _limit_task(b, "ledger/core#7", 10.0, 0.0, "review:2")
    assert b.policy.per_task_usd == 10.0
    with pytest.raises(AppAuthError, match="later stages' shares"):
        _limit_task(b, "ledger/core#7", 10.0, 7.5, "ready")


# -- the report ------------------------------------------------------------------

def rec(issue, stage, action, vendor, usd, **extra):
    return {"repo": "aj78607860/ledgerslab", "issue": issue, "digest": "d" * 64,
            "stage": stage, "action": action, "vendor": vendor, "attempt": 1, "peer": "p",
            "head": None, "usd": usd, **extra}


def test_summary_shows_where_the_money_went():
    empty = "the model kept sending empty replies; 17 unreadable replies"
    econ = {"calls": 10, "input": 50000, "cached": 30000, "output": 2000, "reasoning": 500,
            "steps": 8, "unreadable": 0, "models": ["google/gemini-x"]}
    tasks = {
        128: [rec(128, "ready", "start", "google", 0),
              rec(128, "ready", "failed", "google", 1.766, reason=empty),
              rec(128, "ready", "passed", "google", 2.04, econ=econ),
              rec(128, "review:2", "failed", "anthropic", 0.013,
                  reason="the task budget ran out")],
        130: [rec(130, "ready", "passed", "anthropic", 1.965),   # before numbers were signed
              rec(130, "review:1", "passed", "google", 0.505)],
    }
    r = summarise(tasks)
    assert r["total"]["usd"] == pytest.approx(6.289)
    assert r["total"]["failed_usd"] == pytest.approx(1.779)
    assert r["total"]["waste_share"] == pytest.approx(0.283, abs=0.001)
    assert r["total"]["broken_model_usd"] == pytest.approx(1.766)
    assert r["stages"]["ready"]["attempts"] == 3 and r["stages"]["ready"]["cached_share"] == 0.6
    assert r["vendors"]["anthropic"]["input"] is None        # unknown stays unknown
    assert r["models"]["google/gemini-x"]["reasoning"] == 500
    assert r["tasks"]["128"]["last"] == "review:2:failed"
    assert summarise({})["total"]["waste_share"] is None


def test_report_reads_only_verified_main_lane_records():
    secret = b"s" * 32

    def signed(data, key=secret):
        payload = canonical(data)
        mac = hmac.new(key, b"ledgerslab-pilot-v1\0" + payload, hashlib.sha256).hexdigest()
        return f"<!-- ll-pilot-v1 {base64.urlsafe_b64encode(payload).decode().rstrip('=')} {mac} -->"

    good = rec(7, "ready", "passed", "openai", 0.5)
    comments = [{"user": {"login": "bot[bot]"}, "body": signed(good)},
                {"user": {"login": "bot[bot]"}, "body": signed({**good, "usd": 99}, b"x" * 32)},
                {"user": {"login": "someone"}, "body": signed({**good, "usd": 98})},
                {"user": {"login": "bot[bot]"}, "body": signed({**good, "lane": "a", "usd": 97})},
                {"user": {"login": "bot[bot]"}, "body": signed({**good, "issue": 8, "usd": 96})}]

    class GH:
        repo, base = "AJ78607860/ledgerslab", "/repos/x"

        def get(self, path):
            return comments

    gh = GH()
    gh.repo = "aj78607860/ledgerslab"
    assert read_records(gh, 7, "bot[bot]", secret) == [good]


def test_openrouter_actual_charge_is_used_when_reported():
    """Cache discounts show in the task's own dollars, not only on the invoice."""
    from runtime.budget import BudgetPolicy
    pricing = {("openrouter", "google/gemini-x"): (1.0, 1.0)}   # $1 per million tokens
    b = Budget(Store(), None, enabled=True, env={}, prices=pricing)
    res = b.reserve("openrouter", "google/gemini-x", "prompt", 100, "t")
    assert b.settle(res, 1_000_000, 0, usage={"cost": 0.25}) == 0.25
    res = b.reserve("openrouter", "google/gemini-x", "prompt", 100, "t")
    assert b.settle(res, 1_000_000, 0, usage={"cost": True}) == pytest.approx(1.0)
    res = b.reserve("openrouter", "google/gemini-x", "prompt", 100, "t")
    assert b.settle(res, 1_000_000, 0, usage={}) == pytest.approx(1.0)
    res = b.reserve("openrouter", "google/gemini-x", "prompt", 100, "t")
    # A reported $0 is not trusted: the limits must not undercount (QA on #144).
    assert b.settle(res, 1_000_000, 0, usage={"cost": 0}) == pytest.approx(1.0)
    assert BudgetPolicy  # imported for the policy-less budget above


def test_partial_numbers_are_unknown_not_zero():
    """QA on #144: a measured record missing a token count, or a record with no
    cost, makes that total unknown rather than quietly low."""
    full = {"calls": 1, "input": 100, "cached": 60, "cache_write": 0, "reasoning": 0,
            "output": 10, "unreadable": 0, "steps": 1, "models": ["m/x"]}
    rec = lambda econ, usd=1.0, action="passed": {"action": action, "stage": "ready",
                                                  "vendor": "v", "usd": usd, "econ": econ}
    r = summarise({1: [rec(full), rec({k: v for k, v in full.items() if k != "cached"})]})
    assert r["total"]["input"] == 200 and r["total"]["cached"] is None
    assert r["total"]["cached_share"] is None
    r = summarise({1: [rec(full), {**rec(full, action="failed"), "usd": None}]})
    assert r["total"]["unpriced"] == 1 and r["total"]["waste_share"] is None
