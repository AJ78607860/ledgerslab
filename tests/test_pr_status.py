"""Quadrahelm QA's pull request status: labels, a commit status and one live
status comment (runtime/pr_status.py), plus the fixer fallback in a pass."""
import pytest

from runtime import pr_status, qa
from runtime.github_app import AppAuthError, WriteClient
from tests.test_qa import CHANGES, GH, HEAD1, HEAD2, LOGIN, PASS, Model, ctx, pr


class StatusGH(GH):
    """The QA fake, plus labels, commit statuses and comment edits."""

    def __init__(self, prs, **kw):
        super().__init__(prs, **kw)
        self.statuses, self.label_log, self._id = [], [], 0

    def write(self, method, rel, body):
        if method == "POST" and rel.endswith("/comments"):
            n = int(rel.split("/")[2])
            self._id += 1
            self.comments.setdefault(n, []).append({"id": self._id, "user": {"login": LOGIN}, "body": body["body"]})
            return {}
        if method == "PATCH" and rel.startswith("/issues/comments/"):
            cid = int(rel.rsplit("/", 1)[1])
            for cs in self.comments.values():
                for c in cs:
                    if c.get("id") == cid:
                        c["body"] = body["body"]
                        return {}
            raise AssertionError("no such comment")
        if method == "POST" and rel.startswith("/statuses/"):
            self.statuses.append((rel.rsplit("/", 1)[1], body["state"], body["context"]))
            return {}
        if rel.startswith("/issues/") and "/labels" in rel:
            n = int(rel.split("/")[2])
            labels = self.prs[n].setdefault("labels", [])
            if method == "POST":
                labels.extend({"name": x} for x in body["labels"] if x not in {l["name"] for l in labels})
            else:
                name = rel.rsplit("/", 1)[1].replace("%3A", ":")
                self.prs[n]["labels"] = [l for l in labels if l["name"] != name]
            self.label_log.append((method, rel))
            return {}
        raise AssertionError((method, rel))

    def labels(self, n=7):
        return sorted(l["name"] for l in self.prs[n].get("labels", []))

    def blocks(self, n=7):
        return [c["body"] for c in self.comments.get(n, []) if pr_status.BLOCK in c["body"]]


def status_ctx(gh, providers, **kw):
    c = ctx(gh, providers, **kw)
    c.publish_status = True
    return c


@pytest.mark.parametrize("result,state", [
    ({"status": "approved"}, "pass"),
    ({"status": "signed off: qa:pass"}, "pass"),
    ({"status": "reviewed: qa:pass", "signoff": False}, "pass"),
    ({"status": "reviewed: qa:pass", "signoff": True}, "reviewing"),
    ({"status": "waiting for CI before sign-off (pending)"}, "reviewing"),
    ({"status": "waiting for CI (pending)"}, "pending"),
    ({"status": "reviewed: qa:changes"}, "changes"),
    ({"status": "fix not pushed"}, "changes"),
    ({"status": "fix pushed", "sha": HEAD2}, "fixing"),
    ({"status": "a person decides (limit)"}, "human"),
    ({"status": "signed off: qa:changes"}, "human"),
    ({"status": "deferred: stopped"}, None),
    ({"status": "error"}, None),
])
def test_every_step_outcome_maps_to_one_state(result, state):
    assert pr_status.classify(result) == state


def test_a_review_with_changes_shows_label_failing_status_and_one_live_block():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [CHANGES])], fixer_kw={"tests": False})
    qa.run(c)
    assert gh.labels() == ["qa:changes"]
    assert gh.statuses[-1] == (HEAD1, "failure", "Quadrahelm QA")
    [block] = gh.blocks()
    assert "`qa:changes`" in block and "R1-F1" in block and "of $3.00" in block and "Round | 1" in block
    # Next pass: the fix fails, then the only other vendor is the reviewer, so a person decides.
    qa.run(c)
    qa.run(c)
    assert gh.labels() == ["needs-human"]
    assert gh.statuses[-1][1] == "failure" and len(gh.blocks()) == 1      # edited in place, never a second block


def test_a_pass_shows_success_and_clears_stale_labels():
    gh = StatusGH([pr()])
    gh.prs[7]["labels"] = [{"name": "qa:changes"}, {"name": "qa:pending"}]
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [PASS])], ws_kw={"test_code": 1})
    qa.run(c)
    assert gh.labels() == ["qa:pass"] and gh.statuses[-1] == (HEAD1, "success", "Quadrahelm QA")


def test_waiting_for_ci_is_pending():
    gh = StatusGH([pr()], ci="pending")
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [PASS])])
    qa.run(c)
    assert gh.labels() == ["qa:pending"] and gh.statuses[-1][1] == "pending"


def test_a_new_head_clears_the_old_state_even_when_qa_defers():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [CHANGES])])
    qa.run(c)
    assert gh.labels() == ["qa:changes"]
    gh.prs[7]["head"]["sha"] = HEAD2
    pr_status.publish(c, gh.prs[7], {"pr": 7, "status": "deferred: stopped"})
    assert gh.labels() == ["qa:pending"] and gh.statuses[-1] == (HEAD2, "pending", "Quadrahelm QA")
    assert f"`{HEAD2[:7]}`" in gh.blocks()[0]


def test_needs_human_set_by_a_person_is_never_removed_by_qa():
    gh = StatusGH([pr()])
    gh.prs[7]["labels"] = [{"name": "needs-human"}]
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [PASS])])
    qa.run(c)
    assert "needs-human" in gh.labels()
    assert not any("needs-human" in rel for m, rel in gh.label_log if m == "DELETE")


def test_needs_human_set_by_qa_for_an_older_head_is_cleared():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [CHANGES])], fixer_kw={"tests": False})
    for _ in range(3):
        qa.run(c)
    assert gh.labels() == ["needs-human"]
    gh.prs[7]["head"]["sha"] = HEAD2
    pr_status.publish(c, gh.prs[7], {"pr": 7, "status": "waiting for CI (pending)"})
    assert gh.labels() == ["qa:pending"]


def test_publishing_never_breaks_qa():
    gh = GH([pr()])                     # the plain fake refuses every write but comments
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [CHANGES])])
    out = qa.run(c)
    assert out[0]["status"] == "reviewed: qa:changes"
    assert any(e.get("status_publish") == "failed" for e in c.events)


def test_status_is_off_unless_switched_on():
    gh = StatusGH([pr()])
    c = ctx(gh, [Model("anthropic"), Model("openai", [CHANGES])])
    qa.run(c)
    assert gh.statuses == [] and gh.labels() == [] and gh.blocks() == []


def test_a_fixer_that_gives_up_hands_over_to_another_vendor_in_the_same_pass():
    gh = GH([pr()])
    c = ctx(gh, [Model("anthropic"), Model("x-ai"), Model("openai", [CHANGES])], fixer_kw={"tests": False})
    qa.run(c)                                            # openai reviews: changes
    c.fix_fallbacks = 1
    out = qa.run(c)
    fixes = [r for r in qa.records(gh, 7, LOGIN, qa_secret()) if r.get("kind") == "fix"]
    assert len({f.get("fixer_vendor") for f in fixes}) == 2      # two different fixers in one pass
    assert out[0]["status"] in qa.FIX_GAVE_UP or out[0]["status"].startswith("a person decides")


def qa_secret():
    from tests.test_qa import SECRET
    return SECRET


class _T:
    def __init__(self, own=None):
        self.calls, self.own = [], own or {"user": {"login": "x[bot]"}, "body": "<!-- quadrahelm-status v1 -->"}

    def __call__(self, method, url, headers, data=None):
        self.calls.append((method, url))
        if method == "GET":
            return 200, self.own
        return 200, {}


def _client(own=None):
    w = WriteClient("t", {}, None, "AJ78607860/ledgerslab")
    t = _T(own)
    w.get = lambda path: t("GET", path, {})[1]
    w._send = lambda *a, **k: {}
    return w


@pytest.mark.parametrize("method,rel,body", [
    ("POST", f"/statuses/{HEAD1}", {"state": "success", "context": "CI"}),
    ("POST", f"/statuses/{HEAD1}", {"state": "approved", "context": "Quadrahelm QA"}),
    ("PATCH", "/issues/comments/5", {"body": "anything"}),
    ("DELETE", "/issues/7/labels/qa%3Aother", {}),
    ("DELETE", "/issues/7/labels/hold", {}),
])
def test_the_write_client_allows_only_qas_own_status(method, rel, body):
    with pytest.raises(AppAuthError):
        _client().write(method, rel, body)


def test_the_write_client_refuses_editing_someone_elses_comment():
    w = _client({"user": {"login": "AJ78607860"}, "body": "<!-- quadrahelm-status v1 --> mine"})
    with pytest.raises(AppAuthError):
        w.write("PATCH", "/issues/comments/5", {"body": "<!-- quadrahelm-status v1 --> x"})


def test_the_write_client_permits_qas_own_status_writes():
    sent = []
    w = _client()
    w.transport = lambda method, url, headers, data, timeout: (sent.append((method, url)) or (200, b"{}"))
    w.write("POST", f"/statuses/{HEAD1}", {"state": "pending", "context": "Quadrahelm QA", "description": "x"})
    w.write("DELETE", "/issues/7/labels/qa%3Achanges", {})
    w.write("PATCH", "/issues/comments/5", {"body": "<!-- quadrahelm-status v1 --> updated"})
    assert [m for m, _ in sent] == ["POST", "DELETE", "PATCH"]


def test_qa_vendors_never_build_or_fix_and_roles_are_shown():
    """AJ, 23 Dec 2026: the vendor that does QA never builds or improves the same change."""
    from tests.test_qa import SECRET
    gh = StatusGH([pr()])
    # anthropic is preferred as fixer, but every reviewer is excluded from fixing.
    c = status_ctx(gh, [Model("anthropic"), Model("x-ai"), Model("openai", [CHANGES])], fixer_kw={"tests": False})
    c.fix_fallbacks = 1
    for _ in range(3):
        qa.run(c)
    recs = qa.records(gh, 7, LOGIN, SECRET)
    judges = {r.get("qa_vendor") for r in recs if r.get("kind") in ("review", "signoff")}
    fixers = {r.get("fixer_vendor") for r in recs if r.get("kind") == "fix"}
    authors = {a for r in recs if r.get("kind") == "review" for a in (r.get("authors") or [])}
    assert judges and fixers and not (judges & fixers) and not (judges & authors)
    block = gh.blocks()[0]
    assert "| Reviewed by | openai |" in block and "| Built by |" in block and "| Fixed by |" in block


def test_a_later_round_reviewer_is_never_chosen_as_fixer():
    hist = [{"kind": "review", "qa_vendor": "openai", "head": HEAD1},
            {"kind": "review", "qa_vendor": "x-ai", "head": HEAD2, "authors": ["anthropic"]}]
    chosen = qa.pick([Model("anthropic"), Model("x-ai"), Model("openai")],
                     {"x-ai", *{r["qa_vendor"] for r in hist}}, prefer="anthropic")
    assert chosen.vendor == "anthropic"
    assert qa.pick([Model("x-ai"), Model("openai")], {"x-ai", "openai"}) is None
