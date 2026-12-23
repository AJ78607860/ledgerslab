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
    for bad in ("AJ78607860/ledgerslab", "a/b,A/B", "nope", "a/b:c:d:e", "a/../b", "a/b:../x",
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
            raise RuntimeError("no AGENTS.md here")
        if "/contents/CLAUDE.md" in url:
            seen.append("CLAUDE.md")
        return real(url)
    gh.get = get
    t = Layer()
    out = qa.run(private_ctx(gh, [layer(t, pin="openai", data_class="personal")], required_check="build"))
    assert out[0]["status"] == "waiting for CI (missing)"          # GH's runs are called "tests", not "build"
    out = qa.run(private_ctx(gh, [layer(t, pin="openai", data_class="personal")]))
    assert out[0]["status"] == "reviewed: qa:pass" and seen == ["CLAUDE.md"]
    assert "REQUIRED CI CHECK `tests`" in t.calls[0]["messages"][0]["content"]


def test_the_pass_takes_at_most_its_limit_of_pull_requests():
    gh = GH([pr(n) for n in (7, 8, 9)])
    out = qa.run(private_ctx(gh, [layer(Layer(), pin="openai", data_class="personal")], max_prs=1))
    assert [o["status"] for o in out] == ["reviewed: qa:pass", "deferred: this repository's limit for one pass",
                                          "deferred: this repository's limit for one pass"]


# --------------------------------------------------------- the review App ---

class App:
    def __init__(self, perms=None, selection="selected", repos=("AJ78607860/Caliber",), token_perms=None,
                 token_repos=None, transport=None):
        self.perms = perms if perms is not None else {"metadata": "read", "contents": "read",
                                                       "pull_requests": "read", "issues": "write",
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
