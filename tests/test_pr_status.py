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
        self.statuses, self.label_log, self._id, self.events = [], [], 0, {}

    def get(self, url):
        if "/events" in url.split("?")[0]:
            n = int(url.split("?")[0].split("/")[-2])
            return self.events.get(n, []) if "&page=1" in url or "page=" not in url else []
        return super().get(url)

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
                self.events.setdefault(n, []).extend(
                    {"event": "labeled", "label": {"name": x}, "actor": {"login": LOGIN}} for x in body["labels"])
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
    w = WriteClient("t", {}, None, "AJ78607860/ledgerslab", bot_login="x[bot]")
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


# ---- round 2 (Quadrahelm QA review of c9d5d73) ----

def test_r2f1_the_write_token_asks_for_status_write_when_granted_and_accepts_it():
    import json
    from runtime.github_app import GitHubApp, write_client
    from tests.fake_github import PEM
    asked = []

    def api(granted_level):
        def call(method, url, headers, body, timeout):
            if url.endswith("/access_tokens"):
                req = json.loads(body)
                asked.append(req["permissions"].get("statuses"))
                return 201, json.dumps({"token": "tok" * 10, "permissions": req["permissions"],
                                        "repositories": [{"full_name": "AJ78607860/ledgerslab"}]}).encode()
            raise AssertionError(url)
        return call
    base = {"contents": "write", "pull_requests": "write", "issues": "write", "metadata": "read"}
    w = write_client(GitHubApp("1", PEM, transport=api("write")),
                     {"id": 1, "permissions": {**base, "statuses": "write"}}, "AJ78607860/ledgerslab")
    assert asked[-1] == "write" and w.permissions["statuses"] == "write"
    write_client(GitHubApp("1", PEM, transport=api("read")),
                 {"id": 1, "permissions": {**base, "statuses": "read"}}, "AJ78607860/ledgerslab")
    assert asked[-1] == "read"          # not granted: read only, labels and the comment still work


def _pushing(c, gh):
    """Make the fake fixer's push move the live pull request to the pushed head."""
    make = c.make_ws

    def make_ws(branch):
        ws = make(branch)
        push = ws.commit_and_push

        def commit_and_push(*a, **k):
            sha = push(*a, **k)
            gh.prs[7]["head"]["sha"] = sha
            return sha
        ws.commit_and_push = commit_and_push
        return ws
    c.make_ws = make_ws


def test_r2f2_a_pushed_fix_is_shown_on_the_pushed_head_not_the_rejected_one():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [Model("anthropic"), Model("x-ai"), Model("openai", [CHANGES])],
                   ws_kw={"test_code": 0}, fixer_kw={"tests": True})
    _pushing(c, gh)
    qa.run(c)                                      # openai: changes on HEAD1
    out = qa.run(c)                                # a fixer pushes HEAD2
    assert out[0]["status"] == "fix pushed" and out[0]["sha"] == HEAD2
    assert gh.statuses[-1] == (HEAD2, "pending", "Quadrahelm QA")
    assert not any(sha == HEAD1 and st == "pending" for sha, st, _ in gh.statuses[1:])
    assert gh.labels() == ["qa:fixing"] and f"`{HEAD2[:7]}`" in gh.blocks()[0]


def test_r2f2_a_push_that_is_not_the_live_head_says_nothing_about_it():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [Model("anthropic")])
    assert pr_status.publish(c, gh.prs[7], {"status": "fix pushed", "sha": HEAD2}) is None
    assert gh.statuses == [] and gh.labels() == []


def test_r2f3_a_persons_hold_through_a_human_outcome_survives_a_head_change():
    gh = StatusGH([pr()])
    gh.prs[7]["labels"] = [{"name": "needs-human"}]                 # a person put it on
    c = status_ctx(gh, [Model("anthropic")])
    pr_status.publish(c, gh.prs[7], {"status": "a person decides (limit)"})
    assert "human=0" in gh.blocks()[0]                              # QA did not add it, so it does not own it
    gh.prs[7]["head"]["sha"] = HEAD2
    pr_status.publish(c, gh.prs[7], {"status": "waiting for CI (pending)"})
    assert "needs-human" in gh.labels()
    assert not any("needs-human" in rel for m, rel in gh.label_log if m == "DELETE")


def test_r2f3_qa_does_not_remove_needs_human_a_person_reapplied_after_qa():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [CHANGES])], fixer_kw={"tests": False})
    for _ in range(3):
        qa.run(c)
    assert gh.labels() == ["needs-human"]
    gh.events[7].append({"event": "labeled", "label": {"name": "needs-human"}, "actor": {"login": "AJ78607860"}})
    gh.prs[7]["head"]["sha"] = HEAD2
    pr_status.publish(c, gh.prs[7], {"status": "waiting for CI (pending)"})
    assert "needs-human" in gh.labels()


def test_r2f6_another_bots_marked_comment_is_refused_and_no_identity_fails_closed():
    w = _client({"user": {"login": "dependabot[bot]"}, "body": "<!-- quadrahelm-status v1 --> theirs"})
    with pytest.raises(AppAuthError):
        w.write("PATCH", "/issues/comments/5", {"body": "<!-- quadrahelm-status v1 --> x"})
    w = _client()
    w.bot_login = None
    with pytest.raises(AppAuthError):
        w.write("PATCH", "/issues/comments/5", {"body": "<!-- quadrahelm-status v1 --> x"})


def test_r2f7_a_deferral_on_the_same_head_keeps_the_verdict():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [CHANGES])])
    qa.run(c)
    assert gh.labels() == ["qa:changes"]
    n_status = len(gh.statuses)
    c.stopped = (lambda calls=[]: calls.append(1) or len(calls) > 1)   # let run start, stop the step
    qa.run(c)
    assert gh.labels() == ["qa:changes"] and len(gh.statuses) == n_status


def test_r2f7_a_deferral_after_the_head_moved_refreshes_to_the_new_head():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [CHANGES])])
    qa.run(c)
    snapshot = {**gh.prs[7], "head": dict(gh.prs[7]["head"])}
    gh.prs[7]["head"]["sha"] = HEAD2                                     # moved on since the snapshot
    original = qa.step

    def deferring(ctx_, pr_):
        raise qa.Deferred("head moved")
    qa.step = deferring
    try:
        c.gh.get = (lambda get: (lambda url: snapshot if url.endswith("/pulls?state=open&base=staging&per_page=100&page=1") else get(url)))(c.gh.get)
        qa.run(c, only=7)
    finally:
        qa.step = original
    assert gh.labels() == ["qa:pending"] and gh.statuses[-1] == (HEAD2, "pending", "Quadrahelm QA")
    assert f"`{HEAD2[:7]}`" in gh.blocks()[0]


def test_r2f8_the_comment_calls_the_counted_amount_by_its_name():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [CHANGES])])
    qa.run(c)
    block = gh.blocks()[0]
    assert "| Counted against the QA limit | $" in block and "QA spend" not in block


def test_r2f9_earlier_reviewers_and_sign_off_vendors_are_never_chosen_as_fixer():
    """Through the real fixer path: signed history holds an earlier reviewer
    (x-ai) and a sign-off vendor (google), both otherwise eligible and ranked
    first; the fixer must be the one vendor that never judged this PR."""
    from tests.test_qa import SECRET
    gh = StatusGH([pr()])
    old = "c" * 40
    item = {"id": "R1-F1", "severity": "blocker", "file": "runtime/x.py", "line": 1, "problem": "p", "fix": "f"}
    for rec in ({"kind": "review", "round": 1, "verdict": "changes", "qa_vendor": "x-ai", "head": old,
                 "authors": ["anthropic"], "fixable": True, "items": [item], "at": 1.0, "cost_usd": 0.01},
                {"kind": "signoff", "verdict": "changes", "qa_vendor": "google", "head": old, "items": [item], "at": 2.0, "cost_usd": 0.01},
                {"kind": "review", "round": 2, "verdict": "changes", "qa_vendor": "openai", "head": HEAD1,
                 "authors": ["anthropic"], "fixable": True, "items": [item], "at": 3.0, "cost_usd": 0.01}):
        gh.comments.setdefault(7, []).append({"id": 900 + len(gh.comments.get(7, [])), "user": {"login": LOGIN},
                                              "body": qa.note_comment("r", "x", SECRET,
                                                                      {"repo": gh.repo.lower(), "pr": 7, **rec})})
    c = status_ctx(gh, [Model("x-ai"), Model("google"), Model("openai"), Model("mistral")],
                   fixer_kw={"tests": False})
    c.fix_fallbacks = 0
    qa.run(c)
    fixes = [r for r in qa.records(gh, 7, LOGIN, SECRET) if r.get("kind") == "fix"]
    assert fixes and {f["fixer_vendor"] for f in fixes} == {"mistral"}


def test_r2f4_r2f5_the_pending_job_respects_the_switch_and_never_overwrites_a_verdict():
    from pathlib import Path
    wf = Path(__file__).resolve().parents[1].joinpath(".github/workflows/qa-pending.yml").read_text()
    assert "vars.LEDGERSLAB_QA_STATUS != 'off'" in wf
    run = wf.split("run: |", 1)[1]
    # The live head and existing Quadrahelm QA statuses are checked before any write.
    first_write = min(run.index("-X POST"), run.index("-X DELETE"))
    assert run.index("pulls/$PR") < first_write and run.index("/statuses?per_page") < first_write
    assert 'select(.context == "Quadrahelm QA")' in run
