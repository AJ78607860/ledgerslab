"""Quadrahelm QA on the AJ LLM Layer, for AJ's other repositories (AJ, 23 Dec 2026).

Pinned vendors keep QA independent; private repositories go only through the
Layer, review and comment only; the review App reads and comments, nothing more.
"""
import json

import pytest

from runtime import qa, qa_repos
from runtime.budget import Budget, BudgetPolicy
from runtime.github_app import AppAuthError
from runtime.providers import AJLayerProvider, ProviderError
from runtime.store import Store
from tests.test_qa import GH, LOGIN, PASS, SECRET, AJ, pr

KEY = "ajllm-app-key-0123456789abcdef0123456789"
URL = "https://aj-llm-layer-prod.onrender.com"
ENV = {"LEDGERSLAB_QA_PROVIDER": "ajllm", "AJ_LLM_LAYER_URL": URL, "AJ_LLM_LAYER_KEY": KEY}


def budget():
    return Budget(Store(), BudgetPolicy(total_usd=20.0), enabled=True, env={})


class Layer:
    """The Layer's /v1/complete: answers from ``provider`` (default: the one asked for)."""

    def __init__(self, text=PASS, provider=None, model="gpt-6.2-sol"):
        self.text, self.provider, self.model, self.calls = text, provider, model, []

    def __call__(self, method, url, headers, body, timeout):
        req = json.loads(body)
        self.calls.append(req)
        provider = self.provider or (req.get("providers") or ["openai"])[0]
        return 200, json.dumps({"text": self.text, "provider": provider, "model": self.model,
                                "usage": {"input_tokens": 100, "output_tokens": 50},
                                "cost_usd": 0.01}).encode()


def layer(transport, **kw):
    return AJLayerProvider(URL, kw.pop("budget", None) or budget(), api_key=KEY, transport=transport, **kw)


# --------------------------------------------------------- pinned provider ---

def test_a_pinned_reviewer_asks_the_layer_for_that_vendor_only():
    t = Layer()
    p = layer(t, pin="openai", data_class="personal")
    assert p.vendor == "openai"                      # known before any answer: independence is judged on it
    done = p.complete("s", "hi")
    assert t.calls[0]["providers"] == ["openai"] and "model" not in t.calls[0]
    assert t.calls[0]["data_class"] == "personal"
    assert done.vendor == "openai"


def test_an_answer_from_another_vendor_is_refused_and_still_counted():
    b = budget()
    p = layer(Layer(provider="anthropic"), pin="openai", budget=b)
    with pytest.raises(ProviderError) as e:
        p.complete("s", "hi")
    assert "pinned openai" in str(e.value) and e.value.possibly_billed is True
    assert b.spent() > 0                              # the call was made: never counted as free


def test_an_unnamed_answer_is_refused_when_pinned():
    class Unnamed(Layer):
        def __call__(self, *a):
            status, raw = super().__call__(*a)
            data = json.loads(raw)
            data.pop("provider")
            return status, json.dumps(data).encode()
    with pytest.raises(ProviderError):
        layer(Unnamed(), pin="openai").complete("s", "hi")


def test_vendor_names_are_translated_both_ways():
    t = Layer()
    p = layer(t, pin="x-ai")
    p.complete("s", "hi")
    assert t.calls[0]["providers"] == ["xai"] and p.vendor == "x-ai"


def test_a_refused_reply_settles_at_the_charge_the_layer_reported():
    """QA on #247, R1-F3: a wrong-vendor reply is refused, but its reported
    charge (different from the estimate) is what the ledger and QA count."""
    class Costly(Layer):
        def __call__(self, *a):
            status, raw = super().__call__(*a)
            data = json.loads(raw)
            data["cost_usd"] = 0.0421
            return status, json.dumps(data).encode()
    b = budget()
    p = layer(Costly(provider="anthropic"), pin="openai", budget=b)
    with pytest.raises(ProviderError) as e:
        p.complete("s", "hi")
    assert e.value.possibly_billed is True and e.value.billed_usd == 0.0421
    assert b.spent() == pytest.approx(0.0421)                  # not the reservation estimate


def test_a_refused_reply_with_no_reported_charge_keeps_the_estimate():
    class NoCost(Layer):
        def __call__(self, *a):
            status, raw = super().__call__(*a)
            data = json.loads(raw)
            data.pop("cost_usd")
            return status, json.dumps(data).encode()
    b = budget()
    with pytest.raises(ProviderError) as e:
        layer(NoCost(provider="anthropic"), pin="openai", budget=b).complete("s", "hi")
    assert e.value.billed_usd is None and b.spent() > 0


def test_qa_counts_a_refused_reply_at_its_reported_charge():
    spend = qa.Spend(qa.UNKNOWN_USD)
    err = ProviderError("wrong vendor")
    err.possibly_billed, err.billed_usd = True, 0.0421
    spend.add(getattr(err, "billed_usd", None), None)
    assert spend.unknown == 0 and spend.known == pytest.approx(0.0421)


@pytest.mark.parametrize("spelling", ["xai", "x-ai"])
def test_either_spelling_of_xai_pins_the_same_vendor(spelling):
    """QA on #247, R1-F4: a pin of xai used to reject every correct xai answer."""
    t = Layer()
    p = layer(t, pin=spelling)
    assert p.pin == "x-ai" and p.vendor == "x-ai"
    done = p.complete("s", "hi")                              # the Layer answers as "xai"
    assert t.calls[0]["providers"] == ["xai"] and done.vendor == "x-ai"


def test_xai_and_x_ai_are_one_vendor_in_the_reviewer_list():
    ps = qa_repos.layer_providers({**ENV, "LEDGERSLAB_QA_VENDORS": "openai,xai"}, budget(), "personal")
    assert [p.vendor for p in ps] == ["openai", "x-ai"]
    with pytest.raises(ValueError):
        qa_repos.layer_providers({**ENV, "LEDGERSLAB_QA_VENDORS": "xai,x-ai"}, budget(), "personal")


def test_model_pin_is_sent_and_enforced():
    t = Layer(model="gpt-6.2-sol")
    layer(t, pin="openai", model_pin="gpt-6.2-sol").complete("s", "hi")
    assert t.calls[0]["model"] == "gpt-6.2-sol"
    with pytest.raises(ProviderError):
        layer(Layer(model="gpt-6.1-terra"), pin="openai", model_pin="gpt-6.2-sol").complete("s", "hi")


@pytest.mark.parametrize("kw", [{"pin": "Open AI"}, {"pin": ""}, {"model_pin": "gpt-6.2-sol"},
                                {"pin": "openai", "model_pin": "bad model"}])
def test_bad_pins_are_refused(kw):
    with pytest.raises(ValueError):
        layer(Layer(), **kw)


def test_unpinned_layer_behaves_as_before():
    t = Layer(provider="anthropic")
    p = layer(t)
    assert p.vendor == "ajllm"
    p.complete("s", "hi")
    assert "providers" not in t.calls[0] and p.vendor == "anthropic"


# ------------------------------------------------------------- settings ---

def test_provider_mode_defaults_to_openrouter_and_needs_the_layer_settings():
    assert qa_repos.provider_mode({}) == "openrouter"
    assert qa_repos.provider_mode(ENV) == "ajllm"
    with pytest.raises(ValueError):
        qa_repos.provider_mode({"LEDGERSLAB_QA_PROVIDER": "ajllm", "AJ_LLM_LAYER_URL": URL})
    with pytest.raises(ValueError):
        qa_repos.provider_mode({"LEDGERSLAB_QA_PROVIDER": "something-else"})


def test_one_pinned_reviewer_per_vendor():
    ps = qa_repos.layer_providers(ENV, budget(), "personal")
    assert [p.pin for p in ps] == ["openai", "anthropic"]
    assert {p.data_class for p in ps} == {"personal"} and {p.purpose for p in ps} == {"quadrahelm_qa"}
    ps = qa_repos.layer_providers({**ENV, "LEDGERSLAB_QA_VENDORS": "anthropic, openai, x-ai",
                                   "LEDGERSLAB_QA_TIER": "smart"}, budget(), "non_personal")
    assert [p.vendor for p in ps] == ["anthropic", "openai", "x-ai"] and ps[0].model == "smart"
    for bad in ("openai", "openai,openai", "openai,Bad Vendor"):
        with pytest.raises(ValueError):
            qa_repos.layer_providers({**ENV, "LEDGERSLAB_QA_VENDORS": bad}, budget(), "personal")


def test_repository_list():
    ts = qa_repos.parse_targets(" AJ78607860/Caliber:main , AJ78607860/aj-assistant::ci tests ,x/y:dev:build")
    assert ts == [qa_repos.Target("AJ78607860/Caliber", "main", "tests"),
                  qa_repos.Target("AJ78607860/aj-assistant", None, "ci tests"),
                  qa_repos.Target("x/y", "dev", "build")]
    assert qa_repos.parse_targets("") == []
    for bad in ("AJ78607860/ledgerslab", "a/b,A/B", "nope", "a/b:c:d:e:f", "a/../b", "a/b:../x",
                ",".join(f"a/r{i}" for i in range(21))):
        with pytest.raises(ValueError):
            qa_repos.parse_targets(bad)


def test_dollar_limit_per_repository_and_pass():
    assert qa_repos.max_prs(6.0, 3.0) == 2 and qa_repos.max_prs(0, 3.0) == 0
    assert qa_repos.max_prs(2.9, 3.0) == 0
    for bad in (float("nan"), float("inf"), -1):
        with pytest.raises(ValueError):
            qa_repos.max_prs(bad, 3.0)


# ---------------------------------------------- private repositories in QA ---

def private_ctx(gh, providers, **kw):
    return qa.Context(gh, LOGIN, SECRET, providers, {AJ}, private=True, **kw)


def test_a_private_repository_is_never_reviewed_through_openrouter():
    from tests.test_qa import Model
    gh = GH([pr()])
    with pytest.raises(qa.QAError):
        qa.run(private_ctx(gh, [Model("openai", [PASS])]))
    with pytest.raises(qa.QAError):          # an unpinned Layer reviewer is not enough either
        qa.run(private_ctx(gh, [layer(Layer(), data_class="personal")]))
    with pytest.raises(qa.QAError):          # nor non-personal handling
        qa.run(private_ctx(gh, [layer(Layer(), pin="openai", data_class="non_personal")]))
    assert gh.comments == {}


def test_a_private_repository_is_review_and_comment_only():
    gh = GH([pr()])
    p = [layer(Layer(), pin="openai", data_class="personal")]
    for extra in ({"make_ws": lambda b: None}, {"make_agent": lambda p, w: None}, {"memory": object()}):
        with pytest.raises(qa.QAError):
            qa.run(private_ctx(gh, p, **extra))


def test_a_private_pull_request_is_reviewed_by_a_pinned_independent_vendor():
    gh = GH([pr(branch="claude/caliber-fix")])            # written by Claude: anthropic
    t = Layer()
    ps = [layer(t, pin="anthropic", data_class="personal"), layer(t, pin="openai", data_class="personal")]
    out = qa.run(private_ctx(gh, ps, required_check="tests"))
    assert out == [{"pr": 7, "status": "reviewed: qa:pass", "vendor": "openai"}]
    assert [c["providers"] for c in t.calls] == [["openai"]]       # the author's vendor was never asked
    body = gh.bodies()[-1]
    assert "qa:pass" in body and "openai" in body


def test_the_repositorys_own_check_and_rules_are_used():
    gh = GH([pr()])
    seen = []
    real = gh.get

    def get(url):
        if "/contents/AGENTS.md" in url:
            raise AppAuthError("GitHub GET returned HTTP 404", 404)     # confirmed absent
        if "/contents/CLAUDE.md" in url:
            seen.append("CLAUDE.md")
            return text_file("CALIBER-RULE-7f3a: control accounts only take subledger postings.")
        return real(url)
    gh.get = get
    t = Layer()
    out = qa.run(private_ctx(gh, [layer(t, pin="openai", data_class="personal")], required_check="build"))
    assert out[0]["status"] == "waiting for CI (missing)"          # GH's runs are called "tests", not "build"
    out = qa.run(private_ctx(gh, [layer(t, pin="openai", data_class="personal")]))
    assert out[0]["status"] == "reviewed: qa:pass" and seen == ["CLAUDE.md"]
    prompt = t.calls[0]["messages"][0]["content"]
    assert "REQUIRED CI CHECK `tests`" in prompt
    # QA on #247, R1-F5: the fetched rules reach the reviewer, not just the fetch.
    assert "CALIBER-RULE-7f3a" in prompt


def text_file(text):
    import base64
    return {"encoding": "base64", "content": base64.b64encode(text.encode()).decode()}


def test_agents_md_wins_over_claude_md_and_reaches_the_reviewer():
    gh = GH([pr()])
    real = gh.get

    def get(url):
        if "/contents/AGENTS.md" in url:
            return text_file("AGENTS-RULE-91c2: unknown is not zero.")
        if "/contents/CLAUDE.md" in url:
            return text_file("CLAUDE-RULE-44be: must not be used when AGENTS.md exists.")
        return real(url)
    gh.get = get
    t = Layer()
    assert qa.run(private_ctx(gh, [layer(t, pin="openai", data_class="personal")]))[0]["status"] == "reviewed: qa:pass"
    prompt = t.calls[0]["messages"][0]["content"]
    assert "AGENTS-RULE-91c2" in prompt and "CLAUDE-RULE-44be" not in prompt


def test_the_pass_takes_at_most_its_limit_of_pull_requests():
    gh = GH([pr(n) for n in (7, 8, 9)])
    out = qa.run(private_ctx(gh, [layer(Layer(), pin="openai", data_class="personal")], max_prs=1))
    assert [o["status"] for o in out] == ["reviewed: qa:pass", "deferred: this repository's limit for one pass",
                                          "deferred: this repository's limit for one pass"]


def test_pull_requests_with_no_paid_work_never_use_up_the_pass():
    """QA on #247, R1-F1: two pull requests waiting for a missing check, ahead of
    a ready one, used both slots on every pass and starved the ready one."""
    waiting = {"c" * 40, "d" * 40}

    class Mixed(GH):
        def get(self, url):
            if "/check-runs" in url and any(h in url for h in waiting):
                return {"check_runs": []}                       # the check never started
            return super().get(url)
    gh = Mixed([pr(7, head="c" * 40), pr(8, head="d" * 40), pr(9)])
    t = Layer()
    out = qa.run(private_ctx(gh, [layer(t, pin="openai", data_class="personal")], max_prs=2))
    assert [o["status"] for o in out] == ["waiting for CI (missing)", "waiting for CI (missing)",
                                          "reviewed: qa:pass"]
    assert len(t.calls) == 1


def test_the_pass_limit_is_taken_at_the_paid_reservation():
    gh = GH([pr(n) for n in (7, 8, 9)])
    t = Layer()
    ctx = private_ctx(gh, [layer(t, pin="openai", data_class="personal")], max_prs=2)
    out = qa.run(ctx)
    assert [o["status"] for o in out][:2] == ["reviewed: qa:pass", "reviewed: qa:pass"]
    assert out[2]["status"] == "deferred: this repository's limit for one pass"
    assert ctx.taken == {7, 8} and len(t.calls) == 2
    assert not any("paid review starting" in b for b in gh.comments.get(9, []) for b in [b["body"]])


# --------------------------------------------------------- the review App ---

class App:
    def __init__(self, perms=None, selection="selected", repos=("AJ78607860/Caliber",), token_perms=None,
                 token_repos=None, transport=None):
        self.perms = perms if perms is not None else {"metadata": "read", "contents": "read",
                                                       "pull_requests": "write", "issues": "write",
                                                       "checks": "read"}
        self.selection, self.repos = selection, list(repos)
        self.token_perms, self.token_repos = token_perms, token_repos
        self.transport, self.asked = transport, []

    def installation(self):
        return {"id": 5, "repository_selection": self.selection, "permissions": self.perms}

    def installation_repositories(self, installation):
        return [{"full_name": r} for r in self.repos]

    def app(self):
        return {"slug": "quadrahelm-qa"}

    def _jwt(self):
        return "jwt"

    def _call(self, method, path, token, scheme="Bearer", body=None):
        self.asked.append(body)
        repo = body["repositories"][0]
        full = next(r for r in self.repos if r.split("/")[1] == repo)
        return {"token": "ghs_" + "t" * 36, "permissions": self.token_perms or body["permissions"],
                "repositories": [{"full_name": r} for r in (self.token_repos or [full])]}


def test_the_review_app_may_only_read_and_comment_on_exactly_the_listed_repositories():
    ts = qa_repos.parse_targets("AJ78607860/Caliber")
    app = App()
    qa_repos.verify_qa_installation(app, app.installation(), ts)
    for bad in (App(selection="all"), App(perms={**App().perms, "contents": "write"}),
                App(perms={**App().perms, "administration": "read"}),
                App(perms={"metadata": "read", "contents": "read", "pull_requests": "read", "issues": "read",
                           "checks": "read"}),
                App(perms={"metadata": "read", "contents": "read", "pull_requests": "read", "issues": "write",
                           "checks": "read"}),
                App(repos=("AJ78607860/Caliber", "AJ78607860/ledgerslab")), App(repos=())):
        with pytest.raises(AppAuthError):
            qa_repos.verify_qa_installation(bad, bad.installation(), ts)


def test_each_token_is_one_repository_read_and_comment():
    app = App(repos=("AJ78607860/Caliber", "AJ78607860/aj-assistant"))
    gh = qa_repos.review_client(app, app.installation(), "AJ78607860/Caliber")
    assert app.asked[0]["repositories"] == ["Caliber"]
    assert app.asked[0]["permissions"]["issues"] == "write" and app.asked[0]["permissions"]["contents"] == "read"
    assert "ghs_" not in repr(gh)
    for rel, method in (("/pulls/7/merge", "PUT"), ("/issues/7/labels", "POST"), ("/pulls", "POST"),
                        ("/git/refs", "POST"), ("/pulls/7/reviews", "POST")):
        with pytest.raises(AppAuthError):
            gh.write(method, rel, {"sha": "a" * 40})
    with pytest.raises(AppAuthError):
        qa_repos.review_client(App(token_perms={"contents": "write", "issues": "write"}),
                               App().installation(), "AJ78607860/Caliber")
    with pytest.raises(AppAuthError):
        qa_repos.review_client(App(token_repos=["AJ78607860/Caliber", "AJ78607860/x"]),
                               App().installation(), "AJ78607860/Caliber")


def test_comments_are_sent_with_a_separate_comments_only_token():
    app = App()
    gh = qa_repos.review_client(app, app.installation(), "AJ78607860/Caliber")
    # The second mint asks for the two commenting permissions alone, on the one repository.
    assert app.asked[1] == {"permissions": {"issues": "write", "pull_requests": "write"},
                            "repositories": ["Caliber"]}
    seen = []
    gh.transport = lambda method, url, headers, body, timeout: (
        seen.append((method, headers["Authorization"])) or (201, b"{}"))
    gh._token, gh._comment_token = "ghs_READ", "ghs_SAY"
    gh.write("POST", "/issues/7/comments", {"body": "x"})
    gh.get("/pulls/7")
    assert seen == [("POST", "token ghs_SAY"), ("GET", "token ghs_READ")]
    assert "ghs_SAY" in gh.secret_values() and "ghs_READ" in gh.secret_values()

    class Broad(App):
        def _call(self, method, path, token, scheme="Bearer", body=None):
            resp = super()._call(method, path, token, scheme, body)
            if "contents" not in body["permissions"]:
                resp["permissions"] = {**body["permissions"], "contents": "read"}
            return resp
    with pytest.raises(AppAuthError):
        qa_repos.review_client(Broad(), Broad().installation(), "AJ78607860/Caliber")


class API:
    """api.github.com for the review client: the repository and no open pull requests."""

    def __init__(self):
        self.paths = []

    def __call__(self, method, url, headers, body, timeout):
        path = url.replace("https://api.github.com", "")
        self.paths.append((method, path))
        if path == "/repos/AJ78607860/Caliber":
            return 200, json.dumps({"default_branch": "main"}).encode()
        if path.startswith("/repos/AJ78607860/Caliber/pulls?"):
            return 200, b"[]"
        raise AssertionError(path)


def test_run_others_refuses_anything_but_the_layer():
    with pytest.raises(ValueError):
        qa_repos.run_others({"LEDGERSLAB_QA_REPOS": "AJ78607860/Caliber"}, budget=budget(), trusted={AJ},
                            secret=SECRET, per_pr_usd=3.0, stopped=None, gate=None, app=App(),
                            installation=App().installation())


def test_run_others_reviews_each_repository_on_its_default_branch():
    api = API()
    app = App(transport=api)
    out = qa_repos.run_others({**ENV, "LEDGERSLAB_QA_REPOS": "AJ78607860/Caliber"}, budget=budget(),
                              trusted={AJ}, secret=SECRET, per_pr_usd=3.0, stopped=None, gate=None,
                              app=app, installation=app.installation(), transport=Layer())
    assert out == {"AJ78607860/Caliber": []}
    assert ("GET", "/repos/AJ78607860/Caliber/pulls?state=open&base=main&per_page=100&page=1") in api.paths


def test_one_repository_failing_never_stops_the_others():
    api = API()
    app = App(repos=("AJ78607860/Caliber", "AJ78607860/other"), transport=api)
    out = qa_repos.run_others({**ENV, "LEDGERSLAB_QA_REPOS": "AJ78607860/other,AJ78607860/Caliber"},
                              budget=budget(), trusted={AJ}, secret=SECRET, per_pr_usd=3.0, stopped=None,
                              gate=None, app=app, installation=app.installation(), transport=Layer())
    assert out["AJ78607860/other"][0]["status"] == "error" and out["AJ78607860/Caliber"] == []


def test_workflow_passes_the_settings_and_keeps_the_key_secret():
    text = open(".github/workflows/ledgerslab.yml").read()
    for var in ("LEDGERSLAB_QA_PROVIDER", "LEDGERSLAB_QA_REPOS", "LEDGERSLAB_QA_APP_ID", "AJ_LLM_LAYER_URL"):
        assert f"{var}: ${{{{ vars.{var} }}}}" in text
    for secret in ("AJ_LLM_LAYER_KEY", "LEDGERSLAB_QA_APP_PRIVATE_KEY"):
        assert f"{secret}: ${{{{ secrets.{secret} }}}}" in text
    from runtime.__main__ import SECRET_ENVS
    assert "LEDGERSLAB_QA_APP_PRIVATE_KEY" in SECRET_ENVS and "AJ_LLM_LAYER_KEY" in SECRET_ENVS


# ------------------------------------------------- when the others are swept ---

def _qa_args(others=False, pr=0):
    from types import SimpleNamespace
    return SimpleNamespace(others=others, pr=pr)


def test_other_repositories_are_swept_only_when_asked_for():
    """QA on #247, R1-F2: a run started by one pull request's CI never sweeps
    AJ's other repositories; only --others does, and never with --pr."""
    from runtime.__main__ import sweeps_other_repositories
    env = {"LEDGERSLAB_QA_REPOS": "AJ78607860/Caliber"}
    assert sweeps_other_repositories(_qa_args(), env) is False                  # a CI-triggered run
    assert sweeps_other_repositories(_qa_args(others=True), env) is True
    assert sweeps_other_repositories(_qa_args(others=True, pr=5), env) is False
    assert sweeps_other_repositories(_qa_args(others=True), {}) is False


def test_the_qa_command_accepts_others(monkeypatch):
    import runtime.__main__ as m
    seen = {}
    monkeypatch.setattr(m, "cmd_qa", lambda args: seen.setdefault("others", args.others) and 0 or 0)
    m.main(["qa", "--others"])
    assert seen["others"] is True


def test_workflow_passes_others_only_on_schedule_and_full_manual_runs():
    import pathlib
    wf = pathlib.Path(".github/workflows/ledgerslab.yml").read_text()
    line = next(l for l in wf.splitlines() if "QA_OTHERS:" in l)
    assert "github.event_name == 'schedule'" in line
    assert "github.event_name == 'workflow_dispatch' && github.event.inputs.qa_pr == ''" in line
    assert "workflow_run" not in line
    assert '${QA_OTHERS:+--others}' in wf


# --------------------------------------------------- QA on #247, round 2 ---

def _prod_budget(tmp_path, monkeypatch):
    """The QA command's budget exactly as production builds it: a weekly limit
    and no prices of its own."""
    import runtime.__main__ as m
    monkeypatch.setenv("LEDGERSLAB_PAID_CALLS", "enabled")
    return m.qa_budget(str(tmp_path / "ledger.db"), BudgetPolicy(weekly_usd=50.0))


def test_the_production_qa_budget_prices_layer_reviews_for_ledgers_lab(tmp_path, monkeypatch):
    """R2-F1 / Codex F1: the command built its budget with prices={}, so a
    weekly limit refused every Layer call before it was sent."""
    import runtime.__main__ as m
    from runtime.budget import BudgetRefused
    b = _prod_budget(tmp_path, monkeypatch)
    with pytest.raises(BudgetRefused, match="no price for ajllm/standard"):
        b.reserve("ajllm", "standard", "hi", 10)               # the defect, before the providers load
    t = Layer()
    providers = m.qa_providers(ENV, b, transport=t)
    out = qa.run(qa.Context(GH([pr()]), LOGIN, SECRET, providers, {AJ}))
    assert out[0]["status"] == "reviewed: qa:pass" and len(t.calls) == 1
    assert b.spent() > 0


def test_the_production_qa_budget_prices_layer_reviews_for_a_private_repository(tmp_path, monkeypatch):
    b = _prod_budget(tmp_path, monkeypatch)
    t = Layer()
    ps = qa_repos.layer_providers(ENV, b, "personal", transport=t)
    out = qa.run(private_ctx(GH([pr()]), ps, required_check="tests", max_prs=2))
    assert out[0]["status"] == "reviewed: qa:pass" and len(t.calls) == 1


def test_the_layer_tiers_do_not_change_openrouter_prices(tmp_path, monkeypatch):
    b = _prod_budget(tmp_path, monkeypatch)
    qa_repos.layer_providers(ENV, b, "non_personal", transport=Layer())
    assert {k[0] for k in b.prices} == {"ajllm"}


def test_reviews_deferred_for_no_price_are_reported_as_a_fault():
    import runtime.__main__ as m
    report = [{"pr": 7, "status": "deferred: budget: no price for ajllm/standard; cannot apply limits"}]
    others = {"AJ78607860/Caliber": [{"pr": 3, "status": "deferred: budget: no price for ajllm/standard"}]}
    assert m.unpriced_deferrals(report, others) == 2
    assert m.unpriced_deferrals([{"status": "reviewed: qa:pass"}], {}) == 0


def test_an_automatic_requeue_never_sweeps_the_other_repositories():
    """R2-F2: the requeue job dispatches with a positive chain count."""
    import pathlib
    wf = pathlib.Path(".github/workflows/ledgerslab.yml").read_text()
    line = next(l for l in wf.splitlines() if "QA_OTHERS:" in l)
    assert "fromJSON(github.event.inputs.chain || '0') == 0" in line
    assert 'NEXT=$((CHAIN + 1))' in wf and '-f chain="$NEXT"' in wf      # always 1 or more


def test_a_failed_reservation_write_does_not_use_up_the_slot():
    """R2-F3 / Codex F2: PR 7's reservation cannot be written; PR 8 still gets
    the one slot and is reviewed."""
    class Flaky(GH):
        def write(self, method, rel, body):
            if rel == "/issues/7/comments" and "paid review starting" in body["body"]:
                raise OSError("GitHub refused the comment")
            return super().write(method, rel, body)
    gh = Flaky([pr(7), pr(8)])
    t = Layer()
    ctx = private_ctx(gh, [layer(t, pin="openai", data_class="personal")], max_prs=1)
    out = qa.run(ctx)
    assert out[0]["pr"] == 7 and "could not write the reservation" in out[0]["status"]
    assert out[1] == {"pr": 8, "status": "reviewed: qa:pass", "vendor": "openai"}
    assert ctx.taken == {8} and len(t.calls) == 1


@pytest.mark.parametrize("extra", [{"actions": "read"}, {"statuses": "read"}])
def test_the_review_app_refuses_actions_or_statuses(extra):
    """R2-F4: only the documented permissions are accepted."""
    ts = qa_repos.parse_targets("AJ78607860/Caliber")
    bad = App(perms={**App().perms, **extra})
    with pytest.raises(AppAuthError):
        qa_repos.verify_qa_installation(bad, bad.installation(), ts)
    with pytest.raises(AppAuthError):
        qa_repos.review_client(App(token_perms={**App().perms, **extra}), App().installation(),
                               "AJ78607860/Caliber")


def test_a_repository_can_name_the_app_that_publishes_its_check():
    """R2-F5: the configured App is accepted; a same-named check from another
    App never satisfies the gate."""
    t = qa_repos.parse_targets("AJ78607860/Caliber:main:build:circleci-checks")[0]
    assert (t.check, t.app) == ("build", "circleci-checks")
    assert qa_repos.parse_targets("AJ78607860/Caliber")[0].app == "github-actions"
    with pytest.raises(ValueError):
        qa_repos.parse_targets("AJ78607860/Caliber:main:build:Bad App!")
    assert qa.ci_state(GH([pr()], ci_app="circleci-checks"), pr()["head"]["sha"], "tests",
                       "circleci-checks") == "passed"
    assert qa.ci_state(GH([pr()], ci_app="someone-else"), pr()["head"]["sha"], "tests",
                       "circleci-checks") == "missing"
    assert qa.ci_state(GH([pr()], ci_app="someone-else"), pr()["head"]["sha"], "tests") == "missing"


def test_a_refused_reply_is_signed_and_said_at_its_reported_charge():
    """R2-F6 / Codex F3: the attempt record carries the Layer's reported charge
    (not None) and the comment says it was the reported charge, not a worst case."""
    class Costly(Layer):
        def __call__(self, *a):
            status, raw = super().__call__(*a)
            data = json.loads(raw)
            data["cost_usd"] = 0.0421
            return status, json.dumps(data).encode()
    gh = GH([pr()])
    wrong = layer(Costly(provider="anthropic"), pin="openai", data_class="personal")
    good = layer(Layer(), pin="x-ai", data_class="personal")
    out = qa.run(private_ctx(gh, [wrong, good], required_check="tests"))
    assert out[0]["status"] == "reviewed: qa:pass"
    attempt = next(r for r in qa.records(gh, 7, LOGIN, SECRET) if r["kind"] == "attempt")
    assert attempt["cost_usd"] == pytest.approx(0.0421)
    body = next(b for b in gh.bodies() if "failed after the request was sent" in b)
    assert "the charge the service reported" in body and "worst case" not in body


# ------------------------------------------------------------- round 3 ---

def _rules_gh(agents):
    gh = GH([pr()])
    real = gh.get

    def get(url):
        if "/contents/AGENTS.md" in url:
            if isinstance(agents, Exception):
                raise agents
            return agents
        if "/contents/CLAUDE.md" in url:
            return text_file("CLAUDE-RULE-5d1e: only when AGENTS.md does not exist.")
        return real(url)
    gh.get = get
    return gh


def test_an_empty_agents_md_is_kept_and_claude_md_is_not_swapped_in():
    """R3-F5: an empty AGENTS.md is the repository's rules file, not an absence."""
    t = Layer()
    out = qa.run(private_ctx(_rules_gh(text_file("")), [layer(t, pin="openai", data_class="personal")]))
    assert out[0]["status"] == "reviewed: qa:pass"
    assert "CLAUDE-RULE-5d1e" not in t.calls[0]["messages"][0]["content"]


@pytest.mark.parametrize("failure", [AppAuthError("GitHub GET returned HTTP 500", 500),
                                     AppAuthError("GitHub GET returned HTTP 403", 403),
                                     RuntimeError("connection reset"), OSError("timed out")])
def test_a_failed_read_of_agents_md_defers_and_never_falls_back(failure):
    """R3-F5: only a confirmed 404 falls back to CLAUDE.md; anything else waits."""
    t = Layer()
    out = qa.run(private_ctx(_rules_gh(failure), [layer(t, pin="openai", data_class="personal")]))
    assert out[0]["status"].startswith("deferred: could not read AGENTS.md")
    assert t.calls == []


@pytest.mark.parametrize("run", [
    {"app": None, "head_sha": "HEAD"}, {"head_sha": "HEAD"}, {"app": {}, "head_sha": "HEAD"},
    {"app": {"slug": None}, "head_sha": "HEAD"},
    {"app": {"slug": "github-actions"}}, {"app": {"slug": "github-actions"}, "head_sha": None},
    {"app": {"slug": "github-actions"}, "head_sha": "e" * 40}])
def test_a_check_run_must_name_its_app_and_the_exact_head(run):
    """R3-F2: a same-named successful run that does not state its App or its
    head (or states another head) never satisfies the gate."""
    head = pr()["head"]["sha"]
    r = {"name": "tests", "status": "completed", "conclusion": "success",
         **{k: (head if v == "HEAD" else v) for k, v in run.items()}}

    class One:
        base = "/repos/x"

        def get(self, url):
            return {"check_runs": [r]}
    assert qa.ci_state(One(), head) == "missing"
    ok = {"name": "tests", "status": "completed", "conclusion": "success",
          "app": {"slug": "github-actions"}, "head_sha": head}

    class Good(One):
        def get(self, url):
            return {"check_runs": [ok]}
    assert qa.ci_state(Good(), head) == "passed"


def test_a_budget_refusal_gives_back_the_slot_for_the_next_pull_request():
    """R3-F3: PR 7's review is refused by the budget before any request is sent;
    with a one-slot limit, PR 8 is still reviewed in the same pass."""
    from runtime.budget import BudgetRefused

    class OnceRefused(Budget):
        refused = False

        def reserve(self, *a, **kw):
            if not self.refused:
                self.refused = True
                raise BudgetRefused("weekly budget exhausted")
            return super().reserve(*a, **kw)
    b = OnceRefused(Store(), BudgetPolicy(total_usd=20.0), enabled=True, env={})
    gh = GH([pr(7), pr(8)])
    t = Layer()
    ctx = private_ctx(gh, [layer(t, pin="openai", data_class="personal", budget=b)], max_prs=1)
    out = qa.run(ctx)
    assert out[0]["pr"] == 7 and out[0]["status"].startswith("deferred: budget")
    assert out[1] == {"pr": 8, "status": "reviewed: qa:pass", "vendor": "openai"}
    assert ctx.taken == {8} and len(t.calls) == 1


def test_a_step_that_sent_a_call_keeps_its_slot():
    spend = qa.Spend(0.5)
    ctx = qa.Context(GH([pr()]), LOGIN, SECRET, [], {AJ}, max_prs=1)
    ctx.taken.add(7)
    spend.took_slot = True
    spend.add(0.01)
    qa._return_slot(ctx, 7, spend)
    assert ctx.taken == {7}


def test_a_sweep_with_any_error_exits_non_zero():
    """R3-F4: every repository is tried and reported; any error fails the command."""
    import runtime.__main__ as m
    others = {"AJ78607860/Caliber": [{"pr": 3, "status": "reviewed: qa:pass", "vendor": "openai"}],
              "AJ78607860/Arena": [{"status": "error", "error": "AppAuthError", "detail": "token refused"}]}
    out, code = m.qa_outcome([], others, [])
    assert code == 2 and "1 other-repository result(s) ended in an error" in out["error"]
    assert out["other_repositories"] == others                    # both are still reported
    out, code = m.qa_outcome([], {"AJ78607860/Caliber": others["AJ78607860/Caliber"]}, [])
    assert code == 0 and "error" not in out


# ----------------------------------------------- R3-F1: one weekly allowance ---

def _week_budget(tmp_path, name, monkeypatch, weekly=5.0, agents=0.0):
    import runtime.__main__ as m
    monkeypatch.setenv("LEDGERSLAB_PAID_CALLS", "enabled")
    return m.qa_budget(str(tmp_path / name), BudgetPolicy(weekly_usd=weekly, agents_weekly_usd=agents))


class Pricey(Layer):
    def __init__(self, cost):
        super().__init__()
        self.cost = cost

    def __call__(self, *a):
        status, raw = super().__call__(*a)
        data = json.loads(raw)
        data["cost_usd"] = self.cost
        return status, json.dumps(data).encode()


def test_a_second_run_is_refused_once_the_first_spent_the_week(tmp_path, monkeypatch):
    """R3-F1: each run starts with a fresh runner-local qa.db. The week's signed
    QA records on GitHub are the durable ledger: a second run, on a fresh
    runner, is refused once the first exhausted the weekly allowance."""
    import runtime.__main__ as m
    gh = GH([pr(7)])
    first = _week_budget(tmp_path, "run1.db", monkeypatch)
    out = qa.run(qa.Context(gh, LOGIN, SECRET, m.qa_providers(ENV, first, transport=Pricey(4.999)), {AJ},
                            per_pr_usd=10.0))
    assert out[0]["status"] == "reviewed: qa:pass"
    gh.prs[8] = pr(8)
    del gh.prs[7]
    # Without the durable ledger, a fresh runner would have the whole week again.
    fresh = _week_budget(tmp_path, "run2-unaware.db", monkeypatch)
    t = Layer()
    probe = qa.run(qa.Context(GH([pr(8)]), LOGIN, SECRET, m.qa_providers(ENV, fresh, transport=t), {AJ}))
    assert probe[0]["status"] == "reviewed: qa:pass"
    # With it, the second run counts the first run's signed spend and is refused.
    second = _week_budget(tmp_path, "run2.db", monkeypatch)
    gh.prs[7] = pr(7)
    carried = m.qa_carry({}, second, gh, LOGIN, SECRET)
    assert carried >= 4.999
    t2 = Layer()
    out = qa.run(qa.Context(GH([pr(8)]), LOGIN, SECRET, m.qa_providers(ENV, second, transport=t2), {AJ}))
    assert out[0]["status"].startswith("deferred: budget: weekly budget exhausted")
    assert t2.calls == []


def test_the_agents_openrouter_week_counts_against_the_same_allowance(tmp_path, monkeypatch):
    import runtime.__main__ as m
    b = _week_budget(tmp_path, "ledger.db", monkeypatch, agents=5.0)
    meta = {"label": "ledgerslab-pilot", "usage_weekly": 1.25, "byok_usage_weekly": 0.25,
            "limit": 5.0, "limit_remaining": 3.5, "limit_reset": "weekly", "include_byok_in_limit": True}

    def transport(method, url, headers, body, timeout):
        assert method == "GET" and url.endswith("/api/v1/key")
        return 200, json.dumps({"data": meta}).encode()
    env = {"LEDGERSLAB_PILOT_OPENROUTER_KEY": "sk-or-v1-" + "a" * 40, "LEDGERSLAB_PILOT_KEY_LABEL": "ledgerslab-pilot"}
    # The agents' whole share of the week, not a usage snapshot (R4-F2).
    assert m.qa_carry(env, b, GH([]), LOGIN, SECRET, transport=transport) == 5.0
    assert b.spent() == pytest.approx(5.0)
    with pytest.raises(ValueError, match="does not match"):
        m.qa_carry({**env, "LEDGERSLAB_PILOT_KEY_LABEL": "someone-else"}, b, GH([]), LOGIN, SECRET,
                   transport=transport)
    with pytest.raises(ValueError, match="needs its label"):
        m.qa_carry({"LEDGERSLAB_PILOT_OPENROUTER_KEY": "sk-or-v1-x"}, b, GH([]), LOGIN, SECRET)


def test_a_week_that_cannot_be_read_whole_spends_nothing(tmp_path, monkeypatch):
    import runtime.__main__ as m
    b = _week_budget(tmp_path, "ledger.db", monkeypatch)

    class Broken(GH):
        def get(self, url):
            if url.split("?")[0].endswith("/pulls"):
                return {"message": "Server Error"}
            return super().get(url)
    with pytest.raises(ValueError, match="weekly spend could not be read"):
        m.qa_carry({}, b, Broken([pr()]), LOGIN, SECRET)


def test_every_repository_is_carried_before_any_paid_call_whatever_is_reviewed():
    """R3-F1 and R4-F1: every configured repository's week is counted before
    the run spends anything, also when only Ledger's Lab is reviewed."""
    import inspect

    import runtime.__main__ as m
    src = inspect.getsource(m.cmd_qa)
    assert src.index("qa_repos.carry_others(os.environ, budget, secret)") < src.index("report = qa.run(")
    assert "if sweeps_other_repositories" not in src[:src.index("qa_repos.carry_others(")]
    assert "budget.carry" not in inspect.getsource(qa_repos.run_others)


# ------------------------------------------------------------- round 4 ---

TWO = "AJ78607860/Caliber,AJ78607860/other"


def test_prior_spend_on_a_later_repository_blocks_a_ledgers_lab_call(tmp_path, monkeypatch):
    """R4-F1: spend recorded on the LAST configured repository is counted
    before Ledger's Lab spends, on a run that reviews only Ledger's Lab."""
    import runtime.__main__ as m
    spent = {"AJ78607860/Caliber": 0.0, "AJ78607860/other": 4.99}
    monkeypatch.setattr(qa, "weekly_spent", lambda gh, login, secret, now, since=None: spent[gh.repo])
    b = _week_budget(tmp_path, "ledger.db", monkeypatch)
    app = App(repos=("AJ78607860/Caliber", "AJ78607860/other"))
    env = {**ENV, "LEDGERSLAB_QA_REPOS": TWO}
    assert qa_repos.carry_others(env, b, SECRET, app=app, installation=app.installation()) == 4.99
    t = Layer()
    out = qa.run(qa.Context(GH([pr(8)]), LOGIN, SECRET, m.qa_providers(ENV, b, transport=t), {AJ}))
    assert out[0]["status"].startswith("deferred: budget: weekly budget exhausted")
    assert t.calls == []


def test_a_repository_whose_week_cannot_be_read_spends_nothing(tmp_path, monkeypatch):
    def weekly(gh, login, secret, now, since=None):
        if gh.repo == "AJ78607860/other":
            raise qa.QAError("the week's pull requests could not be read")
        return 0.0
    monkeypatch.setattr(qa, "weekly_spent", weekly)
    b = _week_budget(tmp_path, "ledger.db", monkeypatch)
    app = App(repos=("AJ78607860/Caliber", "AJ78607860/other"))
    with pytest.raises(ValueError, match="could not be read"):
        qa_repos.carry_others({**ENV, "LEDGERSLAB_QA_REPOS": TWO}, b, SECRET, app=app,
                              installation=app.installation())
    with pytest.raises(ValueError, match="could not be read"):          # no QA App: fails closed too
        qa_repos.carry_others({**ENV, "LEDGERSLAB_QA_REPOS": TWO}, b, SECRET)
    assert qa_repos.carry_others(ENV, b, SECRET) == 0.0                   # nothing configured, nothing read


def _key(spent, limit, remaining):
    return {"label": "ledgerslab-pilot", "usage_weekly": spent, "byok_usage_weekly": 0.0,
            "limit": limit, "limit_remaining": remaining, "limit_reset": "weekly",
            "include_byok_in_limit": True}


def _carry(tmp_path, monkeypatch, name, key, weekly=5.0, agents=5.0):
    import runtime.__main__ as m
    b = _week_budget(tmp_path, name, monkeypatch, weekly=weekly, agents=agents)

    def transport(method, url, headers, body, timeout):
        return 200, json.dumps({"data": key}).encode()
    env = {"LEDGERSLAB_PILOT_OPENROUTER_KEY": "sk-or-v1-" + "a" * 40,
           "LEDGERSLAB_PILOT_KEY_LABEL": "ledgerslab-pilot"}
    m.qa_carry(env, b, GH([]), LOGIN, SECRET, transport=transport)
    return b


def _qa_spends(b, cost):
    """Layer QA spends what it can: one review per pull request until refused."""
    import runtime.__main__ as m
    spent, n = 0.0, 0
    while n < 80:
        n += 1
        out = qa.run(qa.Context(GH([pr(n)]), LOGIN, SECRET, m.qa_providers(ENV, b, transport=Pricey(cost)),
                                {AJ}, per_pr_usd=100.0))
        if not out[0]["status"].startswith("reviewed"):
            break
        spent += cost
    return spent


@pytest.mark.parametrize("order", ["qa-first", "agents-first"])
def test_qa_and_the_agents_share_one_weekly_allowance_in_either_order(tmp_path, monkeypatch, order):
    """R4-F2: Layer QA counts the agents' whole ceiling for the week (what their
    key has spent plus what its provider-enforced limit still allows), so the
    two together never pass the weekly budget, whichever spends first. Nothing
    is raised: the agents keep their key's limit, QA gets the rest."""
    from runtime.pilot_spend import weekly_remaining
    # A Layer request reserves six worst-case attempts (R5-F3).
    cap, limit = 50.0, 30.0
    if order == "qa-first":
        b = _carry(tmp_path, monkeypatch, "qa-first.db", _key(0.0, limit, limit), weekly=cap, agents=limit)
        qa_spent = _qa_spends(b, 0.4)
        # Then the agents: their key still allows its whole limit, no more.
        agents_spent = weekly_remaining(_key(0.0, limit, limit), cap)
    else:
        agents_before = 25.0
        b = _carry(tmp_path, monkeypatch, "agents-first.db", _key(agents_before, limit, limit - agents_before),
                   weekly=cap, agents=limit)
        qa_spent = _qa_spends(b, 0.4)
        agents_spent = agents_before + weekly_remaining(_key(agents_before, limit, limit - agents_before), cap)
    assert 0 < qa_spent <= cap - limit
    assert agents_spent <= limit
    assert qa_spent + agents_spent <= cap


def test_a_key_limit_equal_to_the_weekly_budget_leaves_layer_qa_nothing(tmp_path, monkeypatch):
    """The share is AJ's to give: with the agents' key allowed the whole week,
    Layer QA spends nothing rather than letting the two exceed the budget."""
    b = _carry(tmp_path, monkeypatch, "full.db", _key(0.0, 5.0, 5.0))
    assert _qa_spends(b, 0.01) == 0.0


@pytest.mark.parametrize("key, match", [
    ({**_key(0.0, 3.0, 3.0), "limit": None}, "needs a credit limit"),
    ({**_key(0.0, 3.0, 3.0), "limit_remaining": None}, "needs a credit limit"),
    ({**_key(0.0, 3.0, 3.0), "include_byok_in_limit": False, "byok_usage_weekly": 0.2}, "BYOK"),
    ({**_key(0.0, 3.0, 3.0), "usage_weekly": None}, "weekly usage is missing")])
def test_an_agents_key_that_cannot_bound_the_week_stops_qa(tmp_path, monkeypatch, key, match):
    with pytest.raises(ValueError, match=match):
        _carry(tmp_path, monkeypatch, "bad.db", key)


def test_the_two_share_the_allowance_without_waiting_on_each_other():
    """R4-F2's design needs no shared lock between the QA job and the agents'
    jobs: each side's ceiling is fixed before either spends."""
    text = open(".github/workflows/ledgerslab.yml").read()
    assert "group: ledgerslab-qa" in text and "group: ledgerslab-task-" in text
    doc = open("docs/quadrahelm-qa.md").read()
    assert "R4-F2" in doc and "key's limit" in doc


def test_carried_spend_counts_for_limits_but_is_never_a_call(tmp_path):
    """R4-F3: carried amounts are kept apart from invocation records."""
    b = Budget(Store(str(tmp_path / "c.db")), BudgetPolicy(weekly_usd=2.0), enabled=True, env={},
               prices={("openai", "m"): (0.0, 1_000_000.0)})
    b.carry(1.5, "qa:aj78607860/caliber")
    b.carry(0.25, "agents:openrouter")
    report = b.usage_report()
    assert report["total_calls"] == 0 and report["models"] == []
    assert report["carried_usd"] == pytest.approx(1.75)
    assert {c["source"] for c in report["carried"]} == {"qa:aj78607860/caliber", "agents:openrouter"}
    assert b.spent() == pytest.approx(1.75)
    with pytest.raises(Exception, match="weekly budget exhausted"):
        b.reserve("openai", "m", "x", 1)                    # 1 output token = $1: 1.75 + 1 > 2
    res = b.reserve("openai", "m", "", 0)                   # a free call still fits
    b.settle(res, 0, 0)
    report = b.usage_report()
    assert report["total_calls"] == 1 and report["carried_usd"] == pytest.approx(1.75)
    assert report["total_estimated_usd"] == pytest.approx(0.0)


@pytest.mark.parametrize("data", [
    {"encoding": "base64"},                                          # no content field
    {"encoding": "base64", "content": None},
    {"encoding": "base64", "content": 42},
    {"encoding": "base64", "content": "@@not*base64@@"},             # junk is refused, not dropped
    {"encoding": "base64", "content": "QUdF TlRT"}])                  # a space is not GitHub's wrapping
def test_a_malformed_rules_file_defers_without_a_model_call(data):
    """R4-F4: only an explicitly empty file is an empty rules file."""
    t = Layer()
    out = qa.run(private_ctx(_rules_gh(data), [layer(t, pin="openai", data_class="personal")]))
    assert out[0]["status"].startswith("deferred: AGENTS.md")
    assert t.calls == []


def test_githubs_line_wrapped_base64_is_read_whole():
    import base64
    raw = base64.b64encode(("AGENTS-RULE-9f3c " * 20).encode()).decode()
    wrapped = "\n".join(raw[i:i + 60] for i in range(0, len(raw), 60)) + "\n"
    t = Layer()
    out = qa.run(private_ctx(_rules_gh({"encoding": "base64", "content": wrapped}),
                             [layer(t, pin="openai", data_class="personal")]))
    assert out[0]["status"] == "reviewed: qa:pass"
    assert "AGENTS-RULE-9f3c" in t.calls[0]["messages"][0]["content"]


# ------------------------------------------------------- QA round 5 on #247 ---

def _ajllm_budget(tmp_path, weekly):
    from runtime import budget as bmod
    return Budget(Store(str(tmp_path / "r5.db")), BudgetPolicy(weekly_usd=weekly), enabled=True, env={},
                  prices=dict(bmod.DEFAULT_PRICES))


def test_r5f3_a_layer_request_reserves_every_attempt_it_may_bill(tmp_path):
    from runtime import budget as bmod
    assert bmod.DEFAULT_PRICES[("ajllm", "standard")] == tuple(
        bmod.LAYER_MAX_BILLED_ATTEMPTS * p for p in bmod.LAYER_DEAREST_MODEL)
    bound = bmod.cost(bmod.DEFAULT_PRICES[("ajllm", "standard")], bmod.estimate_tokens("p" * 300), 1000)
    b = _ajllm_budget(tmp_path, weekly=bound * 1.5)
    res = b.reserve("ajllm", "standard", "p" * 300, 1000)
    assert res.reserved_usd == pytest.approx(bound)                # stored in full, not one attempt
    with pytest.raises(Exception, match="weekly budget exhausted"):
        b.reserve("ajllm", "standard", "p" * 300, 1000)            # a second one in flight does not fit
    b.settle(res, 100, 50, actual_usd=bound)                       # the Layer billed all six attempts
    assert b.spent() <= bound * 1.5 and not b.store.stopped("provider:ajllm")


def test_r5f3_two_reservations_in_flight_never_settle_past_the_weekly_limit(tmp_path):
    """The independent review's case: both fitted a cap that their bounds passed together."""
    b = _ajllm_budget(tmp_path, weekly=0.4372464)
    held = []
    for _ in range(4):
        try:
            held.append(b.reserve("ajllm", "standard", "p" * 300, 1000))
        except Exception:
            break
    for res in held:
        b.settle(res, None, None, actual_usd=res.reserved_usd)
    assert held and b.spent() <= 0.4372464


def test_r5f3_the_task_and_pull_request_limits_check_the_full_bound(tmp_path):
    from runtime import budget as bmod
    prices = dict(bmod.DEFAULT_PRICES)
    bound = bmod.cost(prices[("ajllm", "standard")], bmod.estimate_tokens("p" * 300), 1000)
    b = Budget(Store(str(tmp_path / "task.db")), BudgetPolicy(per_task_usd=bound * 0.65), enabled=True, env={},
               prices=prices)
    with pytest.raises(Exception, match="per-task budget exhausted"):
        b.reserve("ajllm", "standard", "p" * 300, 1000, task="t")
    # The pull request's limit is checked against the same bound before a call is sent.
    t = Layer()
    p = layer(t, pin="openai")
    worst = qa.worst_case(p, "x" * 1000, qa.REVIEW_TOKENS)
    assert worst == pytest.approx(bmod.cost(prices[("ajllm", "standard")], 1256, qa.REVIEW_TOKENS))
    out = qa.run(qa.Context(GH([pr()]), LOGIN, SECRET, [p], {AJ}, per_pr_usd=worst / 2))
    assert t.calls == [] and "limit" in out[0]["status"]


def test_r5f3_a_charge_above_the_verified_bound_stops_the_layer_route(tmp_path):
    b = _ajllm_budget(tmp_path, weekly=1000.0)
    res = b.reserve("ajllm", "standard", "p" * 300, 1000)
    b.settle(res, 100, 50, actual_usd=res.reserved_usd * 1.01)
    assert b.store.stopped("provider:ajllm")
    with pytest.raises(Exception, match="stop switch"):
        b.reserve("ajllm", "standard", "p", 10)


def test_r5f2_the_agents_share_is_their_key_limit_not_usage_plus_what_is_left():
    import runtime.__main__ as m
    key = {**_key(10.0, 30.0, 25.0)}                             # renewed or not, usage + left = 35
    assert m.agents_week_ceiling(key) == 30.0
    assert m.agents_week_ceiling({**key, "usage_weekly": 0.0, "limit_remaining": 30.0}) == 30.0


@pytest.mark.parametrize("change, match", [
    ({"limit_reset": "daily"}, "reset weekly or never"),
    ({"limit_reset": "monthly"}, "reset weekly or never"),
    ({"include_byok_in_limit": False, "byok_usage_weekly": 0.0}, "BYOK")])
def test_r5f2_a_key_that_cannot_bound_the_same_week_stops_layer_qa(change, match):
    import runtime.__main__ as m
    with pytest.raises(ValueError, match=match):
        m.agents_week_ceiling({**_key(0.0, 3.0, 3.0), **change})


def test_r5f2_layer_qa_counts_the_same_week_as_a_weekly_key():
    import datetime as dt
    import runtime.__main__ as m
    wed = dt.datetime(2026, 12, 23, 15, 30, tzinfo=dt.timezone.utc).timestamp()
    monday = dt.datetime(2026, 12, 21, 0, 0, tzinfo=dt.timezone.utc).timestamp()
    assert m.layer_week_start("weekly", wed) == monday
    assert m.layer_week_start(None, wed) is None                  # a key that never resets: last 7 days


def test_r5f2_a_key_renewing_mid_week_cannot_spend_layer_qas_share(tmp_path, monkeypatch):
    """The key renews on Monday while last week's Layer spend is still inside
    a rolling 7 days: the agents' share stays their limit, and Layer QA's week
    is the key's week, so the two still fit the budget."""
    import runtime.__main__ as m
    seen = {}

    def weekly(gh, login, secret, now, since=None):
        seen["since"] = since
        return 4.0
    monkeypatch.setattr(qa, "weekly_spent", weekly)
    b = _week_budget(tmp_path, "renew.db", monkeypatch, weekly=50.0, agents=30.0)

    def transport(method, url, headers, body, timeout):
        return 200, json.dumps({"data": _key(0.0, 30.0, 30.0)}).encode()  # just renewed
    env = {"LEDGERSLAB_PILOT_OPENROUTER_KEY": "sk-or-v1-" + "a" * 40,
           "LEDGERSLAB_PILOT_KEY_LABEL": "ledgerslab-pilot"}
    total = m.qa_carry(env, b, GH([]), LOGIN, SECRET, transport=transport)
    assert total == 34.0 and seen["since"] is not None and b.week_start == seen["since"]


def test_r5f1_switching_qa_between_providers_keeps_layer_spend_counted(tmp_path, monkeypatch):
    """Layer QA spends, a run on OpenRouter follows (spending from the agents'
    key, inside their share), then Layer QA again: the earlier Layer spend is
    still counted against Layer QA's share, whatever the key's usage now."""
    import runtime.__main__ as m
    monkeypatch.setattr(qa, "weekly_spent", lambda gh, login, secret, now, since=None: 15.0)
    b = _week_budget(tmp_path, "switch.db", monkeypatch, weekly=50.0, agents=30.0)
    after_openrouter = _key(29.0, 30.0, 1.0)                     # the OpenRouter run used the key

    def transport(method, url, headers, body, timeout):
        return 200, json.dumps({"data": after_openrouter}).encode()
    env = {"LEDGERSLAB_PILOT_OPENROUTER_KEY": "sk-or-v1-" + "a" * 40,
           "LEDGERSLAB_PILOT_KEY_LABEL": "ledgerslab-pilot"}
    assert m.qa_carry(env, b, GH([]), LOGIN, SECRET, transport=transport) == 45.0
    assert b.spent() == pytest.approx(45.0)                      # QA has 5 left of its 20 share


def test_r5f1_layer_qa_needs_a_stated_share_and_a_key_inside_it(tmp_path, monkeypatch):
    """Without a stated share a key added mid-week would find its week already spent."""
    import runtime.__main__ as m
    b = m.qa_budget(str(tmp_path / "none.db"), BudgetPolicy(weekly_usd=50.0))
    with pytest.raises(ValueError, match="needs agents_weekly_usd"):
        m.qa_carry({}, b, GH([]), LOGIN, SECRET)
    # No key yet: the agents' share is held back all the same.
    b = _week_budget(tmp_path, "nokey.db", monkeypatch, weekly=50.0, agents=30.0)
    assert m.qa_carry({}, b, GH([]), LOGIN, SECRET) == 30.0
    with pytest.raises(ValueError, match="above their share"):
        _carry(tmp_path, monkeypatch, "big.db", _key(0.0, 40.0, 40.0), weekly=50.0, agents=30.0)


def test_r5f1_every_consumer_of_the_key_refuses_a_limit_above_the_share(tmp_path, monkeypatch):
    from runtime.pilot_spend import pilot_providers
    b = _week_budget(tmp_path, "agents.db", monkeypatch, weekly=50.0, agents=30.0)

    def transport(method, url, headers, body, timeout):
        return 200, json.dumps({"data": _key(0.0, 40.0, 40.0)}).encode()     # inside the week, above the share
    env = {"LEDGERSLAB_PILOT_OPENROUTER_KEY": "sk-or-v1-" + "a" * 40, "LEDGERSLAB_PILOT_KEY_LABEL": "ledgerslab-pilot",
           "LEDGERSLAB_PILOT_MODELS": "openai/a,anthropic/b,x-ai/c"}
    with pytest.raises(ProviderError, match="agents' share"):
        pilot_providers(env, b, transport)


def test_r5f1_openrouter_qa_counts_layer_spend_and_refuses_an_enlarged_share(tmp_path, monkeypatch):
    """Layer QA spends, then QA switches to OpenRouter with the share enlarged."""
    import runtime.__main__ as m
    gh = GH([pr(7)])
    first = _week_budget(tmp_path, "layer.db", monkeypatch, weekly=50.0, agents=30.0)
    qa.run(qa.Context(gh, LOGIN, SECRET, m.qa_providers(ENV, first, transport=Pricey(9.0)), {AJ}, per_pr_usd=20.0))
    same = _week_budget(tmp_path, "same.db", monkeypatch, weekly=50.0, agents=30.0)
    assert m.qa_layer_week_fits({}, same, gh, LOGIN, SECRET) == pytest.approx(9.0)
    enlarged = _week_budget(tmp_path, "enlarged.db", monkeypatch, weekly=50.0, agents=45.0)
    with pytest.raises(ValueError, match="no longer fits"):
        m.qa_layer_week_fits({}, enlarged, gh, LOGIN, SECRET)
    # What QA spent through OpenRouter is inside the agents' share and is not counted twice.
    from tests.test_qa import Model
    other = GH([pr(8)])
    qa.run(qa.Context(other, LOGIN, SECRET, [Model("openai", [PASS], cost=9.0)], {AJ}, per_pr_usd=20.0))
    assert m.qa_layer_week_fits({}, enlarged, other, LOGIN, SECRET) == 0.0


def test_r6f2_removing_the_share_does_not_hide_layer_spend(tmp_path, monkeypatch):
    """Layer QA spends, then QA switches to OpenRouter with no share stated: the
    key may then use the whole week, so the Layer's spend no longer fits."""
    import runtime.__main__ as m
    gh = GH([pr(7)])
    first = _week_budget(tmp_path, "layer6.db", monkeypatch, weekly=50.0, agents=30.0)
    qa.run(qa.Context(gh, LOGIN, SECRET, m.qa_providers(ENV, first, transport=Pricey(9.0)), {AJ}, per_pr_usd=20.0))
    removed = _week_budget(tmp_path, "removed6.db", monkeypatch, weekly=50.0, agents=None)
    with pytest.raises(ValueError, match="no longer fits"):
        m.qa_layer_week_fits({}, removed, gh, LOGIN, SECRET)
    # Another repository's Layer spend counts the same way.
    monkeypatch.setattr(qa_repos, "week_elsewhere", lambda env, secret, **kw: {"a/b": 1.0})
    with pytest.raises(ValueError, match="no longer fits"):
        m.qa_layer_week_fits({}, removed, GH([]), LOGIN, SECRET)
    monkeypatch.undo()
    # Nothing spent on the Layer: a deployment that never used it runs as before.
    assert m.qa_layer_week_fits({}, removed, GH([]), LOGIN, SECRET) == 0.0
    assert m.qa_layer_week_fits({}, m.qa_budget(str(tmp_path / "free6.db"), BudgetPolicy()), gh, LOGIN, SECRET) == 0.0


def test_r6f2_an_unreadable_week_refuses_openrouter_qa_without_a_share(tmp_path, monkeypatch):
    import runtime.__main__ as m

    def unreadable(*a, **kw):
        raise qa.QAError("listing cut short")
    monkeypatch.setattr(qa, "weekly_spent", unreadable)
    with pytest.raises(ValueError, match="could not be read"):
        m.qa_layer_week_fits({}, _week_budget(tmp_path, "cut6.db", monkeypatch, weekly=50.0, agents=None), GH([]),
                             LOGIN, SECRET)


def test_r6f3_ledgers_lab_is_refused_under_every_name(monkeypatch):
    monkeypatch.delenv("LEDGERSLAB_REPOSITORY", raising=False)
    for name in ("LedgersLabAI/ledgerslab", "AJ78607860/ledgerslab"):
        with pytest.raises(ValueError, match="its own pass"):
            qa_repos.parse_targets(name)
    assert qa_repos.parse_targets("new-owner/lab")[0].repo == "new-owner/lab"
    with pytest.raises(ValueError, match="its own pass"):
        qa_repos.parse_targets("new-owner/lab", "New-Owner/Lab")
    # The settings a run was given reach the check, on both paths that read the list.
    env = {"LEDGERSLAB_QA_REPOS": "new-owner/lab", "LEDGERSLAB_REPOSITORY": "New-Owner/Lab"}
    with pytest.raises(ValueError, match="its own pass"):
        qa_repos.week_elsewhere(env, SECRET)
    with pytest.raises(ValueError, match="its own pass"):
        qa_repos.run_others(env, budget=None, trusted={AJ}, secret=SECRET, per_pr_usd=3.0, stopped=None, gate=None)
    monkeypatch.setenv("LEDGERSLAB_REPOSITORY", "new-owner/lab")
    with pytest.raises(ValueError, match="its own pass"):
        qa_repos.parse_targets("new-owner/lab")


@pytest.mark.parametrize("bad", [True, float("nan"), float("inf"), -1.0, "0.1", None])
def test_r6_the_fixer_counts_an_unbelievable_charge_at_its_worst_case(bad):
    class Refusing:
        def chat(self, *a, **kw):
            exc = ProviderError("refused")
            exc.possibly_billed, exc.billed_usd = True, bad
            raise exc
    spend = qa.Spend(5.0)
    with pytest.raises(ProviderError):
        qa._Counted(Refusing(), lambda *_: 0.5, spend).chat("s", [{"role": "user", "content": "x"}])
    assert spend.counted == 0.5


def test_r6_the_policy_itself_refuses_a_boolean_or_oversized_share():
    for bad in ({"agents_weekly_usd": True}, {"agents_weekly_usd": 301}, {"weekly_usd": True}):
        with pytest.raises(ValueError):
            BudgetPolicy(**{"weekly_usd": 300, **bad})


def test_the_agents_share_is_one_setting_and_never_above_the_week():
    from runtime.autonomous import SettingsError, apply, settings
    env = {"LEDGERSLAB": json.dumps({"on": True, "weekly_usd": 300, "agents_weekly_usd": 200})}
    apply(settings(env), env)
    policy = BudgetPolicy.from_env(env)
    assert (policy.weekly_cap, policy.agents_weekly_usd, policy.key_cap) == (300.0, 200.0, 200.0)
    assert BudgetPolicy(weekly_usd=300).key_cap == 300
    for bad in (301, -1, "200", True):
        with pytest.raises(SettingsError):
            settings({"LEDGERSLAB": json.dumps({"weekly_usd": 300, "agents_weekly_usd": bad})})


def test_r5f4_branch_names_are_url_encoded_in_queries():
    asked = []

    class Plus(GH):
        def get(self, url):
            asked.append(url)
            return super().get(url)
    gh = Plus([dict(pr(), base={"ref": "release+stable"})])
    qa.run(qa.Context(gh, LOGIN, SECRET, [], {AJ}), base="release+stable")
    assert any("base=release%2Bstable" in u for u in asked)
    assert not any("base=release+stable" in u for u in asked)
    qa._rules_file(gh, "AGENTS.md", "release+stable") if hasattr(qa, "_rules_file") else None
    assert any("ref=release%2Bstable" in u for u in asked)
