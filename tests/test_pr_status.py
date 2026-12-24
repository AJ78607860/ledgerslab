"""Quadrahelm QA's pull request status: labels, a commit status and one live
status comment (runtime/pr_status.py), plus the fixer fallback in a pass."""
from pathlib import Path

import pytest

from runtime import pr_status, qa
from runtime.github_app import AppAuthError, WriteClient
from tests.test_qa import CHANGES, GH, HEAD1, HEAD2, LOGIN, PASS, Model, ctx, pr

PASSED = "qa:last-review-passed"


def _file(name):
    return Path(__file__).resolve().parents[1].joinpath(name).read_text()


class StatusGH(GH):
    """The QA fake, plus labels, commit statuses and comment edits."""

    def __init__(self, prs, **kw):
        super().__init__(prs, **kw)
        self.statuses, self.label_log, self._id, self.events = [], [], 0, {}
        self.status_desc = {}

    def get(self, url):
        path = url.split("?")[0]
        if "/issues/comments/" in path:
            return next(c for cs in self.comments.values() for c in cs if c.get("id") == int(path.split("/")[-1]))
        if path.endswith("/status") and "/commits/" in path:
            sha = path.split("/")[-2]
            latest = {}
            for s_sha, state, context in self.statuses:
                if s_sha == sha:
                    latest[context] = {"context": context, "state": state,
                                       "description": self.status_desc.get((sha, context), "")}
            return {"statuses": list(latest.values())}
        if "/events" in url.split("?")[0]:
            n = int(url.split("?")[0].split("/")[-2])
            return self.events.get(n, []) if "&page=1" in url or "page=" not in url else []
        return super().get(url)

    def write(self, method, rel, body):
        # The real client's own allow-list: a write it refuses never works here.
        assert any(m == method and pat.match(rel) for m, pat in WriteClient.ALLOWED), (method, rel)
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
            self.status_desc[(rel.rsplit("/", 1)[1], body["context"])] = body.get("description", "")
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
        """The labels but the stage ones, which ``stage`` gives."""
        return sorted(l["name"] for l in self.prs[n].get("labels", []) if not self._is_stage(l["name"]))

    def stage(self, n=7):
        return sorted(l["name"] for l in self.prs[n].get("labels", []) if self._is_stage(l["name"]))

    @staticmethod
    def _is_stage(name):
        return name in (*pr_status.STAGES, pr_status.NEEDS_AJ) or name.startswith("built-by-")

    def blocks(self, n=7):
        return [c["body"] for c in self.comments.get(n, [])
                if pr_status.BLOCK in c["body"] and pr_status.RETIRED not in c["body"]]


class Hooked(StatusGH):
    """Runs ``hook`` once, just before the first write that ``when`` picks."""
    hook = None

    def __init__(self, prs, when=None, hook=None, **kw):
        super().__init__(prs, **kw)
        self.when, self.hook = when, hook

    def write(self, method, rel, body):
        if self.hook and self.when(method, rel, body):
            run, self.hook = self.hook, None
            run()
        return super().write(method, rel, body)


def _outage():
    raise OSError("GitHub refused once")


def _labelling(method, rel, body):
    return method == "POST" and rel.endswith("/labels")


def models(*vendors):
    return [Model(v) for v in vendors]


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
    assert gh.statuses[-1] == (HEAD1, "failure", "Quadrahelm QA (#7)")
    [block] = gh.blocks()
    assert "`qa:changes`" in block and "R1-F1" in block and "of $3.00" in block and "Round | 1" in block
    # Next pass: the fix fails, then the only other vendor is the reviewer, so a person decides.
    qa.run(c)
    qa.run(c)
    assert gh.labels() == ["qa:needs-human"]
    assert gh.statuses[-1][1] == "failure" and len(gh.blocks()) == 1      # edited in place, never a second block


def test_a_pass_shows_success_and_clears_stale_labels():
    gh = StatusGH([pr()])
    gh.prs[7]["labels"] = [{"name": "qa:changes"}, {"name": "qa:pending"}]
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [PASS])], ws_kw={"test_code": 1})
    qa.run(c)
    assert gh.labels() == [PASSED]
    assert [st for st in gh.statuses if st[0] == HEAD1][-1] == (HEAD1, "success", "Quadrahelm QA (#7)")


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
    assert gh.labels() == ["qa:pending"] and gh.statuses[-1] == (HEAD2, "pending", "Quadrahelm QA (#7)")
    assert f"`{HEAD2[:7]}`" in gh.blocks()[0]


def test_needs_human_set_by_a_person_is_never_removed_by_qa():
    gh = StatusGH([pr()])
    gh.prs[7]["labels"] = [{"name": "needs-human"}]
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [PASS])])
    qa.run(c)
    assert "needs-human" in gh.labels()
    assert not any("needs-human" in rel for m, rel in gh.label_log if m == "DELETE")


def test_publishing_never_breaks_qa():
    gh = GH([pr()])                     # the plain fake refuses every write but comments
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [CHANGES])])
    out = qa.run(c)
    assert out[0]["status"] == "reviewed: qa:changes"
    assert any("failed" in str(e.get("status_publish")) for e in c.events)


def test_status_is_off_unless_switched_on():
    gh = StatusGH([pr()])
    c = ctx(gh, [Model("anthropic"), Model("openai", [CHANGES])])
    qa.run(c)
    assert gh.statuses == [] and gh.labels() == [] and gh.blocks() == []


def test_a_fixer_that_gives_up_hands_over_to_another_vendor_in_the_same_pass():
    gh = GH([pr()])
    c = ctx(gh, [Model("anthropic"), Model("x-ai"), Model("openai", [CHANGES])], fixer_kw={"tests": False})
    qa.run(c)                                            # openai reviews: changes
    c.fix_fallbacks, c.chain = 1, 1                      # one extra step: the fallback fixer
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
    ("POST", f"/statuses/{HEAD1}", {"state": "approved", "context": "Quadrahelm QA (#7)"}),
    ("POST", f"/statuses/{HEAD1}", {"state": "success", "context": "Quadrahelm QA"}),
    ("POST", f"/statuses/{HEAD1}", {"state": "success", "context": "Quadrahelm QA (#7) x"}),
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
    w.qa_publisher = True
    w.transport = lambda method, url, headers, data, timeout: (sent.append((method, url)) or (200, b"{}"))
    w.write("POST", f"/statuses/{HEAD1}", {"state": "pending", "context": "Quadrahelm QA (#7)", "description": "x"})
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
    chosen = qa.pick(models("anthropic", "x-ai", "openai"),
                     {"x-ai", *{r["qa_vendor"] for r in hist}}, prefer="anthropic")
    assert chosen.vendor == "anthropic"
    assert qa.pick(models("x-ai", "openai"), {"x-ai", "openai"}) is None


# ---- round 2 (Quadrahelm QA review of c9d5d73) ----

def test_r2f1_the_write_token_asks_for_status_write_when_granted_and_accepts_it():
    from runtime.github_app import GitHubApp, write_client
    from tests.fake_github import PEM
    asked = []
    base = {"contents": "write", "pull_requests": "write", "issues": "write", "metadata": "read"}
    app = GitHubApp("1", PEM, transport=_token_api(asked))
    w = write_client(app, {"id": 1, "permissions": {**base, "statuses": "write"}}, "AJ78607860/ledgerslab",
                     statuses_write=True)
    assert asked[-1]["statuses"] == "write" and w.permissions["statuses"] == "write"
    write_client(app, {"id": 1, "permissions": {**base, "statuses": "read"}}, "AJ78607860/ledgerslab")
    assert asked[-1]["statuses"] == "read"          # not granted: read only, labels and the comment still work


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
    assert gh.statuses[-1] == (HEAD2, "pending", "Quadrahelm QA (#7)")
    assert not any(sha == HEAD1 and st == "pending" for sha, st, _ in gh.statuses[1:])
    assert gh.labels() == ["qa:fixing"] and f"`{HEAD2[:7]}`" in gh.blocks()[0]


def test_r2f2_a_push_that_is_not_the_live_head_says_nothing_about_it():
    gh = StatusGH([pr()])
    c = status_ctx(gh, models("anthropic"))
    out = pr_status.publish(c, gh.prs[7], {"status": "fix pushed", "sha": HEAD2})
    # Nothing is said about HEAD2; the live head QA has not marked yet waits for QA.
    assert out and out["state"] == "pending"
    assert all(sha != HEAD2 for sha, _st, _cx in gh.statuses) and gh.labels() == ["qa:pending"]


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


def test_r2f7_a_deferral_after_the_head_moved_refreshes_to_the_new_head(monkeypatch):
    gh = StatusGH([pr()])
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [CHANGES])])
    qa.run(c)
    gh.prs[7]["head"]["sha"] = HEAD2

    def deferring(ctx_, pr_):
        raise qa.Deferred("head moved")
    monkeypatch.setattr(qa, "step", deferring)
    qa.run(c, only=7)
    assert gh.labels() == ["qa:pending"] and gh.statuses[-1] == (HEAD2, "pending", "Quadrahelm QA (#7)")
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
    c = status_ctx(gh, models("x-ai", "google", "openai", "mistral"),
                   fixer_kw={"tests": False})
    c.fix_fallbacks = 0
    qa.run(c)
    fixes = [r for r in qa.records(gh, 7, LOGIN, SECRET) if r.get("kind") == "fix"]
    assert fixes and {f["fixer_vendor"] for f in fixes} == {"mistral"}


def test_r3f2_r3f3_r3f4_there_is_no_separate_pending_job():
    """QA is the only writer of labels and the status, so no job can race a
    verdict, skip a pull request that shares a head, or run with QA off."""
    root = Path(__file__).resolve().parents[1]
    assert not root.joinpath(".github/workflows/qa-pending.yml").exists()
    for wf in root.joinpath(".github/workflows").glob("*.yml"):
        text = wf.read_text()
        if "statuses: write" in text or "labels[]=qa:" in text:
            assert wf.name == "ledgerslab.yml", wf.name


def test_r3f3_two_pull_requests_on_one_head_each_get_their_own_pending_label():
    gh = StatusGH([pr(7), pr(8)], ci="pending")
    gh.prs[8]["head"]["sha"] = gh.prs[7]["head"]["sha"]
    gh.statuses.append((gh.prs[7]["head"]["sha"], "success", pr_status.CONTEXT))   # another PR's status
    c = status_ctx(gh, models("x-ai", "openai", "google"))
    qa.run(c)
    assert gh.labels(7) == ["qa:pending"] and gh.labels(8) == ["qa:pending"]
    assert len(gh.blocks(7)) == 1 and len(gh.blocks(8)) == 1


def test_r3f1_a_verdict_is_never_published_on_a_head_it_did_not_review():
    gh = StatusGH([pr(7)])
    c = status_ctx(gh, models("x-ai", "openai", "google"))
    import copy
    snapshot = copy.deepcopy(gh.prs[7])
    gh.prs[7]["head"]["sha"] = HEAD2                       # a push lands after the step, before publication
    out = pr_status.publish(c, snapshot, {"pr": 7, "status": "approved", "evaluated": HEAD1})
    assert out and out["state"] == "pending"
    assert PASSED not in gh.labels(7)
    assert all(not (sha == HEAD2 and state == "success") for sha, state, _ in gh.statuses)
    assert HEAD2[:7] in gh.blocks(7)[0] and "`qa:pending`" in gh.blocks(7)[0]
    out = pr_status.publish(c, gh.prs[7], {"pr": 7, "status": "approved", "evaluated": HEAD2})
    assert out["state"] == "pass" and gh.labels(7) == [PASSED]         # same head: the verdict stands


def test_r3f1_a_head_moving_during_a_run_never_carries_the_verdict_over(monkeypatch):
    gh = StatusGH([pr(7)])
    c = status_ctx(gh, models("anthropic", "openai"))
    real = qa.step

    def step_then_push(ctx, p):
        res = real(ctx, p)
        import copy
        moved = copy.deepcopy(gh.prs[7])                # the live PR, not the snapshot step() saw
        moved["head"]["sha"] = HEAD2                    # a push lands before publication
        gh.prs[7] = moved
        return res
    monkeypatch.setattr(qa, "step", step_then_push)
    out = qa.run(c)
    assert pr_status.classify(out[0]) is not None          # a real verdict on HEAD1 ...
    assert gh.labels() == ["qa:pending"]                    # ... is not shown on HEAD2
    assert all(sha != HEAD2 or st == "pending" for sha, st, _cx in gh.statuses)

def _token_api(asked, extra=None):
    """Mints what is asked, plus ``extra``, and notes the permissions asked."""
    import json

    def call(method, url, headers, body, timeout):
        asked.append(json.loads(body)["permissions"])
        return 201, json.dumps({"token": "tok" * 10, "permissions": {**asked[-1], **(extra or {})},
                                "repositories": [{"full_name": "AJ78607860/ledgerslab"}]}).encode()
    return call


def test_r3f5_status_write_is_opt_in_and_an_over_scoped_token_is_refused():
    from runtime.github_app import GitHubApp, write_client
    from tests.fake_github import PEM
    asked = []
    inst = {"id": 1, "permissions": {"contents": "write", "pull_requests": "write", "issues": "write",
                                     "metadata": "read", "statuses": "write"}}
    write_client(GitHubApp("1", PEM, transport=_token_api(asked)), inst, "AJ78607860/ledgerslab")
    assert asked[-1]["statuses"] == "read"                     # default: read, even when the App may write
    write_client(GitHubApp("1", PEM, transport=_token_api(asked)), inst, "AJ78607860/ledgerslab", statuses_write=True)
    assert asked[-1]["statuses"] == "write"                    # the enabled publisher opts in
    with pytest.raises(AppAuthError):
        write_client(GitHubApp("1", PEM, transport=_token_api(asked, {"statuses": "write"})), inst, "AJ78607860/ledgerslab")


def test_r3f5_only_the_enabled_qa_publisher_asks_for_status_write():
    main = _file("runtime/__main__.py")
    assert main.count("statuses_write=") == 1
    seg = main.split("statuses_write=", 1)[1][:200]
    assert 'LEDGERSLAB_QA"' in seg and "LEDGERSLAB_QA_STATUS" in seg


def test_r3f6_finding_fields_render_inert_in_the_status_comment():
    item = {"id": "R1-F1`x", "severity": "major <b>", "file": "a`b`/@someone/x|y.py", "line": 3}
    info = {"round": 1, "verdict": "changes", "open": [item], "counted": 0.1, "limit": 3.0,
            "roles": {"built": "a", "reviewed": "b", "fixed": "–", "signed": "–"}}
    body = pr_status._block({"number": 7}, HEAD1, "changes", info, "passed", human=False)
    line = [ln for ln in body.splitlines() if ln.startswith("- ")][0]
    assert line.count("`") == 4                     # two closed code spans, nothing broken out
    assert "@someone" not in line and "<b>" not in line and "|y" not in line.replace("\\|", "")


# ---- QA round 4 on #248 ----------------------------------------------------

class MovingGH(StatusGH):
    """Moves pull request 7's head to HEAD2 the n-th time the PR is read."""

    def __init__(self, prs, move_on, **kw):
        super().__init__(prs, **kw)
        self.reads, self.move_on = 0, move_on

    def get(self, url):
        if url.split("?")[0].endswith("/pulls/7"):
            self.reads += 1
            if self.reads == self.move_on:
                self.prs[7]["head"]["sha"] = HEAD2
        return super().get(url)


@pytest.mark.parametrize("move_on", [2, 3])
def test_r4f1_a_push_during_publication_never_leaves_a_verdict_on_the_new_head(move_on):
    """Head moves after the first reload (before the label write, move_on=2) or
    right after the writes (move_on=3): the new head ends as qa:pending."""
    gh = MovingGH([pr()], move_on)
    c = status_ctx(gh, models("x-ai", "openai"))
    pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD1})
    assert gh.labels() == ["qa:pending"]
    blocks = gh.blocks()
    assert len(blocks) == 1 and f"quadrahelm-status-head {HEAD2}" in blocks[0]
    assert gh.statuses[-1] == (HEAD2, "pending", "Quadrahelm QA (#7)")


@pytest.mark.parametrize("order", [(7, 8), (8, 7)])
def test_r4f2_two_pull_requests_on_one_commit_keep_their_own_status(order):
    gh = StatusGH([pr(7), pr(8)])
    gh.prs[8]["head"]["sha"] = gh.prs[7]["head"]["sha"]
    c = status_ctx(gh, models("x-ai", "openai"))
    verdict = {7: {"status": "approved", "evaluated": HEAD1}, 8: {"status": "reviewed: qa:changes", "evaluated": HEAD1}}
    for n in order:
        pr_status.publish(c, gh.prs[n], verdict[n])
    latest = {ctxname: state for _sha, state, ctxname in gh.statuses}
    assert latest == {"Quadrahelm QA (#7)": "success", "Quadrahelm QA (#8)": "failure"}


def test_r4f4_and_f5_docs_say_publication_is_delayed_and_who_may_fix():
    doc = _file("docs/quadrahelm-qa.md")
    assert "qa-pending" in doc and "before any paid work" in doc
    assert "it may be the change's own author" in doc


def test_qas_own_stop_label_is_cleared_by_a_later_state_on_a_new_head():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [CHANGES])], fixer_kw={"tests": False})
    for _ in range(3):
        qa.run(c)
    assert gh.labels() == ["qa:needs-human"]
    gh.prs[7]["head"]["sha"] = HEAD2
    pr_status.publish(c, gh.prs[7], {"pr": 7, "status": "waiting for CI (pending)"})
    assert gh.labels() == ["qa:pending"]


def test_r5f3_a_persons_needs_human_survives_every_qa_state_and_head_change():
    gh = StatusGH([pr()])
    gh.prs[7]["labels"] = [{"name": "needs-human"}]
    c = status_ctx(gh, models("anthropic"))
    for head, result in ((HEAD1, {"status": "a person decides (limit)", "evaluated": HEAD1}),
                         (HEAD2, {"status": "waiting for CI (pending)"}),
                         (HEAD2, {"status": "approved", "evaluated": HEAD2})):
        gh.prs[7]["head"]["sha"] = head
        pr_status.publish(c, gh.prs[7], result)
        assert "needs-human" in gh.labels()
    assert not any(rel.endswith("/labels/needs-human") for _m, rel in gh.label_log)


class StatusRefusedGH(MovingGH):
    def write(self, method, rel, body):
        if method == "POST" and rel.startswith("/statuses/"):
            raise RuntimeError("403 statuses")
        return super().write(method, rel, body)


def test_r5f1_a_refused_status_write_still_runs_the_final_head_check():
    gh = StatusRefusedGH([pr()], 3)                      # the head moves after the writes
    c = status_ctx(gh, models("x-ai", "openai"))
    pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD1})
    assert gh.labels() == ["qa:pending"]                 # the old verdict never stays on the new head
    assert any(e.get("status_publish") == "status failed" for e in c.events)


def test_r5f1_a_read_only_status_token_skips_the_status():
    gh = StatusGH([pr()])
    gh.permissions = {"statuses": "read"}
    c = status_ctx(gh, models("x-ai", "openai"))
    pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD1})
    assert gh.labels() == [PASSED] and gh.statuses == []


def test_r5f2_a_new_head_shows_pending_before_any_paid_step_and_never_over_a_verdict(monkeypatch):
    gh = StatusGH([pr()], ci="passed")
    seen = []
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [CHANGES])], fixer_kw={"tests": False})
    real = qa.step

    def watching(ctx_, pr_):
        seen.append(list(gh.labels()))
        return real(ctx_, pr_)
    monkeypatch.setattr(qa, "step", watching)
    qa.run(c)
    monkeypatch.undo()
    assert seen[0] == ["qa:pending"]                     # pending was shown before the paid review
    assert pr_status.publish_pending(c, gh.prs[7]) is None   # a signed verdict on this head: never overwritten
    assert gh.labels() == ["qa:changes"]


def test_r5f4_the_checklist_stays_visible_after_a_fix_is_pushed():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [CHANGES])], fixer_kw={"tests": False})
    qa.run(c)
    gh.prs[7]["head"]["sha"] = HEAD2                     # a fix landed; no review on it yet
    pr_status.publish(c, gh.prs[7], {"status": "fix pushed", "sha": HEAD2})
    assert "R1-F1" in gh.blocks()[-1] and "Open findings" in gh.blocks()[-1]


def test_r5f5_a_default_write_client_cannot_remove_qa_labels():
    from runtime.github_app import AppAuthError
    w = _client()
    with pytest.raises(AppAuthError):
        w.write("DELETE", "/issues/7/labels/qa%3Apass", {})
    w.qa_publisher = True
    w.transport = lambda method, url, headers, data, timeout: (200, b"{}")
    w.write("DELETE", "/issues/7/labels/qa%3Apass", {})


# --- QA round 6 on #248 (R6-F1..R6-F5) and the #249 R4-F1 recovery case ---

def test_r6f1_a_pass_label_is_taken_back_when_the_head_moves_after_the_writes():
    gh = MovingGH([pr()], 3)                       # moves right after the label write
    c = status_ctx(gh, models("x-ai", "openai"))
    pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD1})
    assert PASSED not in gh.labels()


def test_r6f1_a_pass_label_is_taken_back_when_the_final_head_read_fails():
    class Failing(StatusGH):
        reads = 0

        def get(self, url):
            if url.split("?")[0].endswith("/pulls/7"):
                self.reads += 1
                if self.reads == 3:
                    raise OSError("GitHub unreachable")
            return super().get(url)
    gh = Failing([pr()])
    c = status_ctx(gh, models("x-ai", "openai"))
    pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD1})
    assert PASSED not in gh.labels()
    assert any(e.get("status_publish") == "head check failed" for e in c.events)


def test_r6f1_docs_call_the_label_the_last_reviewed_state():
    doc = _file("docs/quadrahelm-qa.md")
    assert "last reviewed state" in doc and "commit status is the authority" in doc


def test_r6f2_pending_only_shows_new_heads_with_no_model_call_and_never_over_a_verdict():
    gh = StatusGH([pr(7), pr(8)])
    gh.prs[8]["head"]["sha"] = HEAD2
    review = Model("openai", [CHANGES])
    c = status_ctx(gh, [Model("anthropic"), review], fixer_kw={"tests": False})
    qa.run(c, only=7)                              # #7 gets a signed qa:changes on HEAD1
    calls = list(review.calls)
    out = qa.mark_pending(c)
    assert gh.labels(7) == ["qa:changes"]          # never over a verdict
    assert gh.labels(8) == ["qa:pending"]
    assert {o["pr"]: o["status"] for o in out}[8] == "pending shown"
    assert review.calls == calls                   # no model call


def workflow_jobs():
    """The workflow's text before its jobs, and each job's own text. Read by
    indentation, so the test needs no YAML package."""
    import re
    text = _file(".github/workflows/ledgerslab.yml")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    triggers, body = re.split(r"^jobs:$", code, maxsplit=1, flags=re.M)
    parts = re.split(r"^  ([\w-]+):$", body, flags=re.M)
    return triggers, dict(zip(parts[1::2], parts[2::2]))


def test_r6f2_the_workflow_wakes_on_pull_request_opens_and_pushes_without_paid_calls():
    import re
    triggers, jobs = workflow_jobs()
    assert re.search(r"^  workflow_run:\n(?:    .*\n)*?    types: \[requested, completed\]$", triggers, re.M)
    pending = jobs["qa-pending"]
    assert "github.event.action == 'requested'" in pending and "refs/heads/main" in pending
    assert "qa --pending-only" in pending
    assert "LEDGERSLAB_PAID_CALLS" not in pending and "OPENROUTER" not in pending
    assert not re.search(r"^\s+ref:", pending, re.M)               # never pull request code
    assert "github.event.action == 'completed'" in jobs["qa"]
    assert "github.event.action == 'completed'" in jobs["discover"]


def test_r6f3_a_failed_label_write_is_retried_on_the_next_pass():
    gh = Hooked([pr()], lambda m, rel, b: m == "DELETE", _outage)
    c = status_ctx(gh, models("x-ai", "openai"))
    pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD1})
    assert gh.labels() == [PASSED]
    gh.prs[7]["head"]["sha"] = HEAD2                 # a push: the old qa:pass must go
    pr_status.publish(c, gh.prs[7], {"status": "deferred: stopped"})
    assert "labels=retry" in gh.blocks()[0] and PASSED in gh.labels()
    # The comment already names HEAD2, but the label update never finished: the
    # pending pass and a deferred step both retry it.
    assert pr_status.publish_pending(c, gh.prs[7]) is not None
    assert gh.labels() == ["qa:pending"] and "labels=ok" in gh.blocks()[0]


def test_r6f4_an_unchanged_state_posts_no_further_commit_status():
    gh = StatusGH([pr()])
    c = status_ctx(gh, models("x-ai", "openai"))
    for _ in range(5):
        pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD1})
    assert len(gh.statuses) == 1
    pr_status.publish(c, gh.prs[7], {"status": "reviewed: qa:changes", "evaluated": HEAD1})
    assert len(gh.statuses) == 2 and gh.statuses[-1][1] == "failure"


def test_r6f5_only_the_qa_publisher_may_add_qa_labels():
    from runtime.github_app import AppAuthError
    w = _client()
    w.transport = lambda method, url, headers, data, timeout: (200, b"[]")
    with pytest.raises(AppAuthError):
        w.write("POST", "/issues/7/labels", {"labels": ["qa:pass"]})
    with pytest.raises(AppAuthError):
        w.write("POST", "/issues/7/labels", {"labels": ["working:ledgerslab", "QA:Pass"]})
    w.qa_publisher = True
    w.write("POST", "/issues/7/labels", {"labels": ["qa:pass"]})


def test_r6f5_ordinary_labels_still_work_for_other_clients():
    w = _client()
    w.transport = lambda method, url, headers, data, timeout: (200, b"[]")
    if any(m == "POST" and pat.match("/issues/7/labels") for m, pat in w.ALLOWED):
        w.write("POST", "/issues/7/labels", {"labels": ["needs-human"]})


def test_249_r4f1_a_head_back_on_an_approved_commit_shows_its_verdict_not_pending():
    gh = StatusGH([pr()], ci="passed")
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [PASS])], ws_kw={"test_code": 1})
    qa.run(c)
    assert gh.labels() == [PASSED]
    gh.prs[7]["head"]["sha"] = HEAD2
    pr_status.publish(c, gh.prs[7], {"status": "deferred: stopped"})
    assert gh.labels() == ["qa:pending"]
    gh.prs[7]["head"]["sha"] = HEAD1                 # back on the reviewed commit
    pr_status.publish(c, gh.prs[7], {"status": "deferred: stopped"})
    assert gh.labels() == [PASSED]
    assert [st for st in gh.statuses if st[0] == HEAD1][-1] == (HEAD1, "success", "Quadrahelm QA (#7)")


def test_a_head_moved_back_shows_its_own_signed_verdict_not_the_other_heads_label():
    gh = StatusGH([pr()], ci="passed")
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [CHANGES])], fixer_kw={"tests": False})
    qa.run(c)                                        # head 1: signed qa:changes
    assert gh.labels() == ["qa:changes"]
    gh.prs[7]["head"]["sha"] = HEAD2
    pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD2})
    assert gh.labels() == [PASSED]
    gh.prs[7]["head"]["sha"] = HEAD1                 # back on the commit that needs changes
    out = qa.mark_pending(c)
    assert out == [{"pr": 7, "status": "changes shown"}]
    assert gh.labels() == ["qa:changes"] and HEAD1 in gh.blocks()[0]
    posted = len(gh.statuses)
    assert qa.mark_pending(c) == [{"pr": 7, "status": "unchanged"}] and len(gh.statuses) == posted


def test_a_failed_status_write_is_retried_alone_on_the_next_pass():
    gh = Hooked([pr()], lambda m, rel, b: rel.startswith("/statuses/"), _outage)
    c = status_ctx(gh, models("x-ai", "openai"))
    qa.mark_pending(c)
    assert gh.statuses == [] and "status=retry" in gh.blocks()[0]
    labelled = len(gh.label_log)
    qa.mark_pending(c)                               # writes work again
    assert [s[1] for s in gh.statuses] == ["pending"] and "status=ok" in gh.blocks()[0]
    assert len(gh.label_log) == labelled             # the label that had landed is not written twice
    qa.mark_pending(c)
    assert len(gh.statuses) == 1


# -- QA round 7 on #248 and round 5 on #249 -----------------------------------
def test_r7f3_two_first_publications_leave_exactly_one_status_comment():
    """The pending and the paid job both find no comment, then both post."""
    gh = Hooked([pr()], lambda m, rel, b: rel.endswith("/comments"))     # the other job publishes first, in between
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [PASS])])
    gh.hook = lambda: pr_status.publish(c, gh.prs[7], {"status": "reviewed: qa:changes", "evaluated": HEAD1})
    pr_status.publish(c, gh.prs[7], {"status": "waiting for CI (pending)", "evaluated": HEAD1})
    assert len(gh.blocks()) == 1 and "`qa:pending`" in gh.blocks()[0]
    retired = [x["body"] for x in gh.comments[7] if pr_status.RETIRED in x["body"]]
    assert len(retired) == 1 and pr_status.BLOCK in retired[0]       # the write client only edits marked comments
    pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD1})
    assert len(gh.blocks()) == 1 and f"`{PASSED}`" in gh.blocks()[0]


class Outage(StatusGH):
    """Once the comment is posted, reading the pull request fails, and so does
    every write with the method ``refuse``."""
    down, refuse = False, "DELETE"

    def get(self, url):
        if self.down and url.split("?")[0].endswith("/pulls/7"):
            raise RuntimeError("502")
        return super().get(url)

    def write(self, method, rel, body):
        if self.down and method == self.refuse:
            raise RuntimeError("502")
        out = super().write(method, rel, body)
        self.down = self.down or rel.endswith("/comments")
        return out


def test_r7f2_a_pass_label_that_could_not_be_taken_back_is_retried():
    gh = Outage([pr()])
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [PASS])])
    pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD1})
    assert gh.labels() == [PASSED] and "labels=retry" in gh.blocks()[0]
    gh.write = lambda *a: StatusGH.write(gh, *a)       # GitHub is back
    gh.down = False
    assert pr_status.publish_pending(c, gh.prs[7]) is not None        # put right on the next pass
    assert gh.labels() == ["qa:pending"] and "labels=ok" in gh.blocks()[0]


def _paged(first_page_only=False, fail=False):
    class Paged(StatusGH):
        def get(self, url):
            path = url.split("?")[0]
            if path.endswith("/status") and "/commits/" in path:
                if fail:
                    raise RuntimeError("502")
                mine = super().get(url)["statuses"]
                other = [{"context": f"other {i}", "state": "success", "description": ""} for i in range(100)]
                page = int(url.split("&page=")[1]) if "&page=" in url else 1
                return {"statuses": other if page == 1 else mine if page == 2 else []}
            return super().get(url)
    return Paged


def test_r7f6_an_unchanged_status_on_a_later_page_is_not_posted_again():
    gh = _paged()([pr()])
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [PASS])])
    for _ in range(3):
        pr_status.publish(c, gh.prs[7], {"status": "waiting for CI (pending)", "evaluated": HEAD1})
    assert len(gh.statuses) == 1


def test_r7f6_a_failed_status_lookup_is_retried_later_not_posted_blind():
    gh = _paged(fail=True)([pr()])
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [PASS])])
    pr_status.publish(c, gh.prs[7], {"status": "waiting for CI (pending)", "evaluated": HEAD1})
    assert gh.statuses == [] and "status=retry" in gh.blocks()[0]


def test_249_r5f2_a_signed_verdict_shows_even_when_the_next_step_defers():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [CHANGES])], fixer_kw={"tests": False})
    pr_status.publish(c, gh.prs[7], {"status": "waiting for CI (new head)", "evaluated": HEAD1})
    assert gh.labels() == ["qa:pending"]
    c.publish_status = False
    qa.run(c)                                            # signs qa:changes, shows nothing
    c.publish_status = True
    pr_status.publish(c, gh.prs[7], {"status": "deferred: stopped"})
    assert gh.labels() == ["qa:changes"] and gh.statuses[-1][1] == "failure"
    assert "`qa:changes`" in gh.blocks()[0]


# -- QA round 8 on #248 -------------------------------------------------------
def test_r8f1_no_label_claims_that_the_current_head_passed():
    assert "qa:pass" not in {label for label, *_ in pr_status.STATES.values()}
    gh = StatusGH([pr()])
    gh.prs[7]["labels"] = [{"name": "qa:pass"}]                      # left by an earlier version
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [PASS])])
    pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD1})
    assert gh.labels() == [PASSED] and gh.statuses == [(HEAD1, "success", "Quadrahelm QA (#7)")]


def test_r8f2_each_branch_has_its_own_pending_queue():
    _triggers, jobs = workflow_jobs()
    group = jobs["qa-pending"].split("concurrency:", 1)[1].split("cancel-in-progress", 1)[0]
    assert "head_repository.id" in group and "github.event.workflow_run.head_branch" in group
    assert "group: ledgerslab-qa\n" in jobs["qa"]                    # the paid queue is still a single one


class Listed(StatusGH):
    """Lists pull requests by branch, and in pages of 100, as GitHub does."""

    def get(self, url):
        path, _, query = url.partition("?")
        if path.endswith("/pulls"):
            from urllib.parse import parse_qs
            q = {k: v[0] for k, v in parse_qs(query).items()}
            rows = [p for _n, p in sorted(self.prs.items())
                    if "head" not in q or q["head"] == f"{self.repo.split('/')[0]}:{p['head']['ref']}"]
            page = int(q.get("page", 1))
            return rows[(page - 1) * 100:page * 100]
        return super().get(url)


def test_r8f3_a_missing_number_is_found_by_branch_or_by_a_whole_sweep():
    gh = Listed([pr(n) for n in range(1, 251)])
    for n, p in gh.prs.items():
        p["head"]["ref"] = f"feature/{n}&base=main"
        p["head"]["sha"] = f"{n:040x}"
    c = status_ctx(gh, [])
    assert qa.mark_pending(c, branch="feature/240&base=main") == [{"pr": 240, "status": "pending shown"}]
    assert qa.mark_pending(c, only=239) == [{"pr": 239, "status": "pending shown"}]
    gh.prs[239]["labels"], gh.comments = [], {240: gh.comments[240]}
    assert gh.labels(240) == ["qa:pending"] and gh.labels(239) == []
    out = qa.mark_pending(c)
    assert len(out) == 250 and out[-1] == {"pr": 250, "status": "pending shown"}
    assert {"pr": 240, "status": "unchanged"} in out


def test_r8f3_the_workflow_passes_the_branch_and_skips_forks():
    _triggers, jobs = workflow_jobs()
    job = jobs["qa-pending"]
    assert "QA_BRANCH: ${{ github.event.workflow_run.head_branch }}" in job
    assert '"--branch=${QA_BRANCH:?' in job and "pull_requests[0]" not in job and '"$QA_HEAD_REPO" != "$LEDGERSLAB_REPOSITORY"' in job
    assert "${{" not in job.split("run: |")[-1]                      # event text never becomes shell code


def _fix_record(gh, sha, ok=True):
    gh.comments.setdefault(7, []).append({"id": 700, "user": {"login": LOGIN}, "body": qa.note_comment(
        "fix pushed", "x", qa_secret(), {"repo": gh.repo.lower(), "pr": 7, "head": HEAD1, "kind": "fix",
                                         "from_head": HEAD1, "fixer_vendor": "x-ai", "round": 1, "at": 1.0,
                                         "pushed": sha, "cost_usd": 0.01, "ok": ok})})


def test_r8f4_a_fix_published_while_the_pending_job_writes_stays_visible():
    gh = Hooked([pr()], _labelling)                  # between the pending job's read and write
    gh.prs[7]["head"]["sha"] = HEAD2
    c = status_ctx(gh, [])

    def paid():
        _fix_record(gh, HEAD2)
        pr_status.publish(c, gh.prs[7], {"status": "fix pushed", "sha": HEAD2})
    gh.hook = paid
    assert qa.mark_pending(c) == [{"pr": 7, "status": "fixing shown"}]
    assert gh.labels() == ["qa:fixing"] and len(gh.blocks()) == 1 and "`qa:fixing`" in gh.blocks()[0]
    # Waiting for CI on that commit does not flip it back, and nothing is posted twice.
    posted = len(gh.statuses)
    pr_status.publish(c, gh.prs[7], {"status": "waiting for CI (pending)", "evaluated": HEAD2})
    assert qa.mark_pending(c) == [{"pr": 7, "status": "unchanged"}]
    assert gh.labels() == ["qa:fixing"] and len(gh.statuses) == posted


def test_r8f4_a_fix_that_was_not_pushed_or_is_not_the_head_does_not_count():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [])
    _fix_record(gh, HEAD2)
    _fix_record(gh, None, ok=False)
    qa.mark_pending(c)
    assert gh.labels() == ["qa:pending"]


def test_r8f5_a_duplicate_comment_that_could_not_be_superseded_is_retried():
    gh = Hooked([pr()], lambda m, rel, b: m == "PATCH" and pr_status.RETIRED in b["body"])
    c = status_ctx(gh, [])
    qa.mark_pending(c)
    gh.comments[7].append({"id": 99, "user": {"login": LOGIN}, "body": gh.blocks()[0]})   # the other job's
    gh.hook = _outage
    assert qa.mark_pending(c) == [{"pr": 7, "status": "pending partly shown (comment failed)"}]
    assert len(gh.blocks()) == 2
    pr_status.publish(c, gh.prs[7], {"status": "deferred: stopped"})  # a deferred pass finishes it too
    assert len(gh.blocks()) == 1
    assert qa.mark_pending(c) == [{"pr": 7, "status": "unchanged"}]


def test_r8f6_the_pending_job_reports_only_what_it_wrote():
    class Refuses(StatusGH):
        refuse = ("/labels", "/statuses/", "/comments")

        def write(self, method, rel, body):
            if any(part in rel for part in self.refuse):
                raise RuntimeError("403")
            return super().write(method, rel, body)
    gh = Refuses([pr()])
    c = status_ctx(gh, [])
    assert qa.mark_pending(c) == [{"pr": 7, "status": "not shown (labels, status, comment failed)"}]
    gh.refuse = ("/statuses/",)
    assert qa.mark_pending(c) == [{"pr": 7, "status": "pending partly shown (status failed)"}]
    gh.refuse = ()
    assert qa.mark_pending(c) == [{"pr": 7, "status": "pending shown"}]
    get = gh.get
    gh.get = lambda url: (_ for _ in ()).throw(RuntimeError("502")) if "/comments" in url else get(url)
    assert qa.mark_pending(c) == [{"pr": 7, "status": "not shown"}]     # a failed read is not "unchanged"


# -- QA round 9 on #248 -------------------------------------------------------
def _real_client(gh, permissions=None):
    """The production WriteClient, with GitHub played by the fake."""
    import json
    from runtime.github_app import API

    def transport(method, url, headers, data, timeout):
        path = url[len(API):]
        if method == "GET":
            return 200, json.dumps(gh.get(path)).encode()
        return 200, json.dumps(gh.write(method, path[len(gh.base):], json.loads(data))).encode()
    w = WriteClient("t", permissions or {"statuses": "write"}, transport, gh.repo, bot_login=LOGIN)
    w.qa_publisher = True
    return w


def test_r9f1_a_new_head_replaces_the_pass_label_through_the_real_client():
    gh = StatusGH([pr()])
    gh.prs[7]["labels"] = [{"name": "qa:pass"}]
    c = status_ctx(gh, [])
    c.gh = _real_client(gh)
    assert pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD1})["outcome"] == "published"
    assert gh.labels() == [PASSED]
    gh.prs[7]["head"]["sha"] = HEAD2
    assert qa.mark_pending(c) == [{"pr": 7, "status": "pending shown"}]
    assert gh.labels() == ["qa:pending"] and "labels=ok" in gh.blocks()[0]


def test_r9f1_the_real_client_takes_the_pass_label_back_when_the_head_moves():
    gh = MovingGH([pr()], 3)                         # moves after the writes
    c = status_ctx(gh, [])
    c.gh = _real_client(gh)
    pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD1})
    assert gh.labels() == ["qa:pending"]
    assert ("DELETE", f"/issues/7/labels/{PASSED.replace(':', '%3A')}") in gh.label_log
    assert not c.events


def test_r9f1_the_client_may_remove_every_label_qa_uses():
    from urllib.parse import quote
    for label in pr_status.QA_LABELS:
        rel = f"/issues/7/labels/{quote(label, safe='')}"
        assert any(m == "DELETE" and pat.match(rel) for m, pat in WriteClient.ALLOWED), label


@pytest.mark.parametrize("reply,label,status", [(PASS, PASSED, "success"), (CHANGES, "qa:changes", "failure")])
def test_r9f2_a_ci_rerun_on_a_judged_commit_keeps_its_verdict(reply, label, status):
    gh = StatusGH([pr()], ci="passed")
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [reply])], ws_kw={"test_code": 1})
    qa.run(c)
    assert gh.labels() == [label]
    posted = len(gh.statuses)
    gh.ci = "pending"                                # CI is run again on the same commit
    pr_status.publish(c, gh.prs[7], {"status": "waiting for CI (pending)", "evaluated": HEAD1})
    assert gh.labels() == [label] and f"`{label}`" in gh.blocks()[0]
    assert gh.statuses[-1][:2] == (HEAD1, status) and len(gh.statuses) == posted


def test_r9f3_the_pending_job_asks_for_a_token_that_cannot_write_contents():
    from runtime.github_app import GitHubApp, write_client
    from tests.fake_github import PEM
    asked = []
    inst = {"id": 1, "permissions": {"contents": "write", "pull_requests": "write", "issues": "write",
                                     "metadata": "read", "checks": "read", "statuses": "write"}}
    write_client(GitHubApp("1", PEM, transport=_token_api(asked)), inst, "AJ78607860/ledgerslab",
                 statuses_write=True, contents_write=False)
    assert asked[-1] == {"contents": "read", "pull_requests": "write", "issues": "write",
                         "metadata": "read", "checks": "read", "statuses": "write"}
    with pytest.raises(AppAuthError):                # a token that carries it anyway is refused
        write_client(GitHubApp("1", PEM, transport=_token_api(asked, {"contents": "write"})), inst,
                     "AJ78607860/ledgerslab", contents_write=False)
    main = _file("runtime/__main__.py")
    qa_command = main.split("def cmd_qa(", 1)[1].split("\ndef ", 1)[0]
    assert "contents_write=not pending_only" in qa_command


def test_r9f4_a_push_that_starts_no_ci_is_shown_by_the_free_sweep():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [])
    pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD1})
    gh.prs[7]["head"]["sha"] = HEAD2                 # conflicts with staging: GitHub starts no CI
    assert qa.mark_pending(c) == [{"pr": 7, "status": "pending shown"}]
    triggers, jobs = workflow_jobs()
    sweep = "7,22,37,52 * * * *"
    assert f'- cron: "{sweep}"' in triggers and "pull_request_target:" not in triggers
    assert f"github.event.schedule == '{sweep}'" in jobs["qa-pending"]
    for other in ("discover", "qa"):                 # nothing else, paid or not, wakes on it
        assert f"github.event.schedule != '{sweep}'" in jobs[other].split("runs-on", 1)[0]
    assert 'if [[ "$GITHUB_EVENT_NAME" != workflow_run ]]' in jobs["qa-pending"]


def test_r9f4_status_runs_never_hide_a_failing_streak():
    from runtime import watchdog
    triggers, _jobs = workflow_jobs()
    assert f"'{watchdog.STATUS_RUN}'" in triggers.split("run-name:", 1)[1].split("\non:", 1)[0]
    failed = {"status": "completed", "conclusion": "failure", "display_title": "ledgerslab"}
    shown = {"status": "completed", "conclusion": "success", "display_title": watchdog.STATUS_RUN}
    assert watchdog._streak([shown, failed, shown, failed]) == [failed, failed]


def test_r9f5_the_status_is_never_offered_as_a_required_check():
    doc = _file("docs/quadrahelm-qa.md")
    assert "Don't make it a required check" in doc and "can't be a required check" in pr_status.__doc__


# -- QA round 10 on #248 ------------------------------------------------------
def test_r10f1_every_push_wakes_the_pending_job_even_one_that_conflicts():
    condition = workflow_jobs()[1]["qa-pending"].split("runs-on", 1)[0]
    assert """contains(fromJSON('["pull_request","push"]'), github.event.workflow_run.event)""" in condition
    ci = _file(".github/workflows/ci.yml")
    assert 'push:' in ci and 'branches: ["**", "!checkpoint/**"]' in ci     # a push run for every branch


def test_r10f2_a_skipped_status_is_added_once_the_permission_is_granted():
    gh = StatusGH([pr()])
    gh.permissions = {"statuses": "read"}
    c = status_ctx(gh, [])
    qa.mark_pending(c)
    assert gh.statuses == [] and "status=skipped" in gh.blocks()[0]
    assert qa.mark_pending(c) == [{"pr": 7, "status": "unchanged"}]
    gh.permissions = {"statuses": "write"}
    assert qa.mark_pending(c) == [{"pr": 7, "status": "pending shown"}]
    assert gh.statuses == [(HEAD1, "pending", "Quadrahelm QA (#7)")] and "status=ok" in gh.blocks()[0]


def test_r10f3_a_label_taken_back_without_a_retry_mark_is_put_right():
    gh = Outage([pr()])
    gh.refuse = "PATCH"
    c = status_ctx(gh, [])
    _verdict_record(gh, HEAD1, "pass")
    pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD1})
    assert gh.labels() == [] and "labels=ok" in gh.blocks()[0]
    gh.write, gh.down = (lambda *a: StatusGH.write(gh, *a)), False       # GitHub is back
    assert qa.mark_pending(c) == [{"pr": 7, "status": "pass shown"}]
    assert gh.labels() == [PASSED] and qa.mark_pending(c) == [{"pr": 7, "status": "unchanged"}]


def _verdict_record(gh, head, verdict):
    gh.comments.setdefault(7, []).append({"id": 701, "user": {"login": LOGIN}, "body": qa.note_comment(
        "r", "x", qa_secret(), {"repo": gh.repo.lower(), "pr": 7, "head": head, "kind": "review", "round": 1,
                                "verdict": verdict, "qa_vendor": "openai", "at": 1.0, "cost_usd": 0.01})})


# -- QA round 11 on #248 ------------------------------------------------------
def test_r11f2_a_stale_commit_status_is_put_right_behind_a_matching_label_and_comment():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [])
    _verdict_record(gh, HEAD1, "pass")
    qa.mark_pending(c)
    assert gh.labels() == [PASSED] and gh.statuses[-1][1] == "success"
    gh.write("POST", f"/statuses/{HEAD1}", {"state": "pending", "context": "Quadrahelm QA (#7)"})   # overlapping job
    assert qa.mark_pending(c) == [{"pr": 7, "status": "pass shown"}]
    assert gh.statuses[-1][1] == "success"
    assert qa.mark_pending(c) == [{"pr": 7, "status": "unchanged"}]


def test_r11f3_a_deferral_refreshes_the_ci_line_and_nothing_else():
    gh = StatusGH([pr()], ci="pending")
    c = status_ctx(gh, [])
    qa.mark_pending(c)
    assert "| CI | pending |" in gh.blocks()[0]
    written = len(gh.statuses), len(gh.label_log)
    gh.ci = "passed"
    pr_status.publish(c, gh.prs[7], {"status": "deferred: stopped"})
    assert "| CI | passed |" in gh.blocks()[0] and gh.labels() == ["qa:pending"]
    assert (len(gh.statuses), len(gh.label_log)) == written


def test_r11_an_unsigned_state_already_shown_for_the_head_is_kept_but_never_a_pass():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [])
    pr_status.publish(c, gh.prs[7], {"status": "too large", "evaluated": HEAD1})
    assert qa.mark_pending(c) == [{"pr": 7, "status": "unchanged"}] and gh.labels() == ["qa:needs-human"]
    pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD1})
    qa.mark_pending(c)
    assert gh.labels() == ["qa:pending"]                 # no signed record says it passed


# -- QA round 12 on #248 ------------------------------------------------------
def test_r12f2_qa_covers_only_branches_whose_pushes_ci_announces():
    gh = StatusGH([pr(branch="checkpoint/issue-5")])      # ci.yml leaves out checkpoint/**
    c = status_ctx(gh, [Model("openai", [PASS])])
    assert qa.mark_pending(c) == [] and gh.labels() == []
    assert qa.run(c) == [{"pr": 7, "status": "not a trusted author or branch: not reviewed"}]


def test_r12f3_a_verdict_signed_for_the_head_that_was_written_wins():
    gh = Hooked([pr()], _labelling)                  # paid QA, after the pending job read the records
    c = status_ctx(gh, [])
    snapshot = {**gh.prs[7], "head": dict(gh.prs[7]["head"])}
    gh.prs[7]["head"]["sha"] = HEAD2                 # moved before the first live read

    def paid():
        _verdict_record(gh, HEAD2, "pass")
        pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD2})
    gh.hook = paid
    assert pr_status.publish_pending(c, snapshot)["state"] == "pass"
    assert gh.labels() == [PASSED] and gh.statuses[-1] == (HEAD2, "success", "Quadrahelm QA (#7)")
    assert f"`{PASSED}`" in gh.blocks()[0]


# -- QA round 13 on #248 ------------------------------------------------------
def test_r13f2_a_head_moved_back_shows_its_own_checklist():
    gh = StatusGH([pr()], ci="passed")
    c = status_ctx(gh, [Model("anthropic"), Model("openai", [CHANGES])])
    qa.run(c)                                        # changes on head 1, with R1-F1 open
    gh.prs[7]["head"]["sha"] = HEAD2
    _verdict_record(gh, HEAD2, "pass")
    qa.mark_pending(c)
    assert "R1-F1" not in gh.blocks()[0]
    gh.prs[7]["head"]["sha"] = HEAD1
    qa.mark_pending(c)
    assert gh.labels() == ["qa:changes"] and "R1-F1" in gh.blocks()[0]


@pytest.mark.parametrize("change", [{"state": "closed"}, {"draft": True}, {"base": {"ref": "main"}}])
def test_r13f3_nothing_is_written_once_a_pull_request_is_no_longer_eligible(change):
    gh = StatusGH([pr()])
    c = status_ctx(gh, [])
    snapshot = dict(gh.prs[7])
    gh.prs[7].update(change)                         # after it was selected, on the same commit
    assert pr_status.publish(c, snapshot, {"status": "approved", "evaluated": HEAD1}) is None
    assert pr_status.publish_pending(c, snapshot) is None
    assert gh.labels() == [] and gh.statuses == [] and gh.blocks() == []


# -- QA round 14 on #248 ------------------------------------------------------
def test_r14f2_every_staging_pull_request_of_the_branch_is_found_and_no_other():
    gh = Listed([pr(7), pr(8), pr(9)])
    gh.prs[7]["base"] = {"ref": "main"}              # same branch, listed first, another base
    gh.prs[9]["head"]["ref"] = "other"
    assert qa.mark_pending(status_ctx(gh, []), branch=gh.prs[7]["head"]["ref"]) == [
        {"pr": 8, "status": "pending shown"}]


def test_r14f3_a_failed_second_read_of_the_records_keeps_the_written_result():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [])
    get = gh.get

    def failing(url):
        if "/comments" in url and gh.blocks():       # only once everything is written
            raise RuntimeError("502")
        return get(url)
    gh.write = lambda *a: (setattr(gh, "get", get), StatusGH.write(gh, *a), setattr(gh, "get", failing))[1]
    pr_status._one_block, one_block = (lambda *a: None), pr_status._one_block
    try:
        assert qa.mark_pending(c) == [{"pr": 7, "status": "pending shown"}]
    finally:
        pr_status._one_block = one_block
    assert gh.labels() == ["qa:pending"]
    assert [e["status_publish"] for e in c.events] == ["records not read again"]


# -- QA round 15 on #248 ------------------------------------------------------
def test_r15f1_opening_a_conflicting_pull_request_starts_the_free_pass_at_once():
    code = "\n".join(x for x in _file(".github/workflows/qa-opened.yml").splitlines() if not x.lstrip().startswith("#"))
    assert "pull_request_target:\n    types: [opened, reopened, ready_for_review, edited]\n    branches: [staging]" in code
    # A privileged event: no checkout, secret or pull request text.
    assert "\npermissions: {}\n" in code and code.count("write") == 1 and "actions: write" in code
    assert "uses:" not in code and "secrets." not in code and "${{" not in code.split("run: ", 1)[1]
    assert "head.repo.full_name == github.repository" in code
    assert "gh workflow run ledgerslab.yml" in code and "--ref main -f status_only=true" in code
    triggers, jobs = workflow_jobs()
    assert "      status_only:" in triggers and triggers.count("inputs.status_only == 'true'") == 1
    assert "inputs.status_only == 'true'" in jobs["qa-pending"].split("runs-on", 1)[0]
    for other in ("discover", "qa"):                 # nothing else, paid or not, wakes on it
        assert "inputs.status_only != 'true' &&" in jobs[other].split("runs-on", 1)[0]


# -- stage labels in the names AJ's other repositories use --------------------
CLAUDE = "built-by-claude"


def test_stage_labels_follow_the_reviews_and_a_push_after_a_pass():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [])
    qa.mark_pending(c)
    assert gh.stage() == [CLAUDE, "review:1"]
    _verdict_record(gh, HEAD1, "changes")
    pr_status.publish(c, gh.prs[7], {"status": "reviewed: qa:changes", "evaluated": HEAD1})
    assert gh.stage() == [CLAUDE, "review:2"]
    pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD1})
    assert gh.stage() == [CLAUDE, "cto:final"]
    gh.prs[7]["head"]["sha"] = HEAD2
    qa.mark_pending(c)
    assert gh.stage() == [CLAUDE, "review:2"] and gh.labels() == ["qa:pending"]
    assert qa.mark_pending(c) == [{"pr": 7, "status": "unchanged"}]


def test_a_review_marked_by_hand_is_never_taken_back():
    gh = StatusGH([pr()])
    gh.prs[7]["labels"] = [{"name": "review:2"}, {"name": "built-by-codex"}]
    qa.mark_pending(status_ctx(gh, []))
    assert gh.stage() == ["built-by-codex", "review:2"]


def test_needs_aj_is_added_when_qa_stops_and_only_qas_own_is_removed():
    stop = {"status": "a person decides (limit)", "evaluated": HEAD1}
    gh = StatusGH([pr()])
    c = status_ctx(gh, [])
    pr_status.publish(c, gh.prs[7], stop)
    assert gh.stage() == [CLAUDE, "needs-aj", "review:1"]
    pr_status.publish(c, gh.prs[7], {"status": "reviewed: qa:changes", "evaluated": HEAD1})
    assert "needs-aj" not in gh.stage()
    # A person's own needs-aj stays, whatever QA does.
    gh = StatusGH([pr()])
    gh.prs[7]["labels"] = [{"name": "needs-aj"}]
    c = status_ctx(gh, [])
    pr_status.publish(c, gh.prs[7], stop)
    pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD1})
    assert "needs-aj" in gh.stage()


def test_needs_aj_taken_away_by_a_person_stays_away_on_that_commit():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [])
    stop = {"status": "a person decides (limit)", "evaluated": HEAD1}
    pr_status.publish(c, gh.prs[7], stop)
    gh.prs[7]["labels"] = [l for l in gh.prs[7]["labels"] if l["name"] != "needs-aj"]
    for _ in range(2):
        pr_status.publish(c, gh.prs[7], stop)
        assert "needs-aj" not in gh.stage()


def test_only_the_qa_publisher_removes_stage_labels():
    w = _client()
    w.transport = lambda method, url, headers, data, timeout: (200, b"[]")
    for lb in ("review%3A1", "review%3A2", "cto%3Afinal", "needs-aj"):
        w.qa_publisher = False
        with pytest.raises(AppAuthError):
            w.write("DELETE", f"/issues/7/labels/{lb}", {})
        w.qa_publisher = True
        w.write("DELETE", f"/issues/7/labels/{lb}", {})
