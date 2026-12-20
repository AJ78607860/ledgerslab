"""Quadrahelm missions: connect, pick a repository, plan a mission, stop.

A thin layer over ``tenancy`` and ``onboarding`` for the command centre.
Everything here is read-only on GitHub: connecting is the customer
installing the GitHub App on GitHub itself, planning reads the repository
through a read-only installation token, and ``CredentialBroker.writer``
still fails closed, so a planned mission is a plan, not running work.

Customer details (repository names, plans) are returned only to the
operator and never written into the shared event stream.
"""
from __future__ import annotations

import os
import re
import secrets
import threading
import time
from pathlib import Path

from .missions import ACTIVE, PLANNED, MissionStore
from .project_settings import SettingsError, ready_to_start, settings_for, validate
from .tenancy import CredentialBroker, TenantError, tenant_dir, tenant_paths
from .workforce import TASK_BUDGETS

EXECUTION_NOTE = ("A plan does nothing by itself. When you press Go, the agents build the chosen "
                  "tasks as pull requests on this repository; a person always merges.")
SUGGEST_TEXT = ("Suggest the most valuable next tasks for this repository: clear the open backlog "
                "first, then build the next most useful feature.")
NO_RUNNER = ("The mission runner isn't switched on for this host yet, so nothing can start. "
             "The mission stays planned; press Go once it is.")
SENT_NOTE = ("Approved and sent to the mission runner. Each task is built by one AI, reviewed "
             "by a different one, red-teamed and tested on the exact change, then waits as a "
             "pull request for a person to merge it.")
# A task's budget cap by kind: the same caps the workforce uses for task sizes.
KIND_CAP = {"build": TASK_BUDGETS["medium"], "fix_trunk": TASK_BUDGETS["medium"],
            "improve": TASK_BUDGETS["small"], "finish_check": TASK_BUDGETS["small"],
            "security_audit": TASK_BUDGETS["small"]}


DONE = {"merged", "closed"}


STEPS = ("Build", "Review", "Red team and final check", "Tests", "Your merge")
STAGE_STEP = {"ready": 0, "review:1": 1, "redteam": 2, "review:2": 2, "awaiting:ci": 3,
              "merge:ready": 4, "done": 5}
VENDORS = {"anthropic": "Claude", "openai": "GPT", "xai": "Grok", "google": "Gemini", "moonshotai": "Kimi",
           "deepseek": "DeepSeek", "qwen": "Qwen", "mistralai": "Mistral"}


def steps_for(progress: dict, led: dict) -> dict:
    """The four steps and a plain line saying what is happening now, from the
    runner's ledger when it has reported, else from the repository alone."""
    status = progress.get("status")
    if status in ("merged", "closed"):
        at = 5
    elif status == "waiting_for_merge":
        at = 4
    else:
        at = STAGE_STEP.get(led.get("stage") or "", 0 if status == "building" else 1)
    who = VENDORS.get((led.get("vendor") or "").lower(), led.get("vendor") or "")
    if status == "needs_you":
        now = "Stopped and waiting for you: see the issue on GitHub"
    elif status == "held":
        now = "Not running: " + str(progress.get("detail") or "not eligible")
    elif at >= 5:
        now = "Done"
    elif at == 4:
        now = "Waiting for you to review and merge the pull request"
    elif at == 3:
        now = "Tests are running on the exact change"
    else:
        now = {0: "Building the change", 1: "A different AI is reviewing the change",
               2: "Red team and final check"}[at] + (f" ({who})" if who else "")
    return {"steps": [{"name": n, "state": "done" if i < at else "now" if i == at else "next"}
                      for i, n in enumerate(STEPS)],
            "now": now, "spend_usd": led.get("spend_usd")}


def report(progress: list[dict]) -> dict:
    """A finished mission's summary: what merged, what waits for a person."""
    counts = {}
    for p in progress:
        counts[p["status"]] = counts.get(p["status"], 0) + 1
    finished = bool(progress) and all(p["status"] in DONE | {"waiting_for_merge"} for p in progress)
    return {"finished": finished, "counts": counts,
            "merged": counts.get("merged", 0), "waiting": counts.get("waiting_for_merge", 0),
            "needs_you": counts.get("needs_you", 0)}


def estimate(plan: dict) -> dict:
    """The most a plan may spend: each task's budget cap, by kind. A cap, not a
    forecast; Ledger's Lab does not guess a duration it hasn't measured."""
    caps = [KIND_CAP.get(t.get("kind"), TASK_BUDGETS["medium"]) for t in plan.get("tasks", [])]
    return {"tasks": len(caps), "max_usd": round(sum(caps), 2),
            "per_task": [{"id": t.get("id"), "max_usd": c}
                         for t, c in zip(plan.get("tasks", []), caps)]}
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,38}")
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
# The Projects page suggests a few tasks right after connecting; the same
# number is planned again when the operator presses Start, so they match.
SUGGEST_MAX = 5
CHANGED = ("The repository changed since Quadrahelm read it, so these suggestions are out of date. "
           "Look at them again, then press Start.")


class MissionsError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


class Missions:
    def __init__(self, registry, state_root: str, app=None, events=None, app_slug=None,
                 clock=time.time, submit=None, executor=None, preview=None):
        self.registry, self.root, self.app = registry, state_root, app
        self.executor = executor          # MissionPublisher, or None: Go only queues
        self.ledger = None                # the Tower's ledger (runs pushed by the runner), read-only
        self.events, self.clock = events, clock
        slug = (app_slug or "").strip().lower()
        self.app_slug = slug if SLUG.fullmatch(slug) else None
        self.install_url = (f"https://github.com/apps/{slug}/installations/new"
                            if SLUG.fullmatch(slug) else None)
        self._broker = CredentialBroker(app, registry) if app is not None else None
        self._lock = threading.Lock()
        if submit is None:
            from .onboarding import submit_mission as submit
        self._submit = submit
        if preview is None:
            from .onboarding import preview_mission as preview
        self._preview = preview
        self._details: dict[int, tuple[float, dict]] = {}   # GitHub's repository details, briefly
        self._suggested: dict[tuple, tuple[float, dict]] = {}  # suggestions, briefly

    # -- reads -------------------------------------------------------------
    def _store(self, iid):
        return MissionStore(tenant_paths(self.root, iid)["missions"])

    def _stores(self):
        for t in self.registry.tenants():
            if tenant_dir(self.root, t.installation_id, create=False).exists():
                yield t, self._store(t.installation_id)

    def status(self) -> dict:
        tenants, missions = [], []
        for t in self.registry.tenants():
            tenants.append({"installation": t.installation_id, "account": t.account_login,
                            "account_type": t.account_type, "status": t.status,
                            "revoked_by": t.revoked_by, "repositories": list(t.repositories)})
        for t, store in self._stores():
            for m in store.list()[:20]:
                missions.append(dict(m, installation=t.installation_id))
        missions.sort(key=lambda m: m["created"], reverse=True)
        return {"app": "configured" if self.app is not None else "not configured",
                "install_url": self.install_url, "tenants": tenants,
                "missions": missions[:30], "execution": EXECUTION_NOTE}

    def get(self, installation, mission_id: str) -> dict | None:
        if not re.fullmatch(r"[0-9a-f]{16}", mission_id or ""):
            return None
        if self.registry.tenant(installation) is None:
            return None
        found = self._store(installation).get(mission_id)
        if found is not None:
            found["estimate"] = estimate(found["plan"])
            issues = next(((e.get("detail") or {}).get("issues")
                           for e in reversed(found.get("events", []))
                           if e.get("kind") == "approved" and (e.get("detail") or {}).get("issues")),
                          None)
            if issues and self._broker is not None:
                repo = found["repository"]
                digests = next(((e.get("detail") or {}).get("digests")
                                for e in reversed(found.get("events", []))
                                if e.get("kind") == "approved"), None)
                found["progress"] = self.progress(installation, repo, issues, found["state"],
                                                  digests)
                led = self._ledger([f"{repo}#{int(n)}" for n in issues])["tasks"]
                for p in found["progress"]:
                    p.update(steps_for(p, led.get(f"{repo}#{p['issue']}") or {}))
                found["spend_usd"] = round(sum((led.get(f"{repo}#{int(n)}") or {}).get("spend_usd", 0)
                                               for n in issues), 4)
                found["report"] = report(found["progress"])
                if found["report"]["finished"]:
                    found["report"]["lessons"] = self.lessons(installation, repo, issues)
        return found

    def _approved_issues(self, installation, mission_id):
        m = self._store(installation).get(mission_id) or {}
        return next(((e.get("detail") or {}).get("issues") for e in reversed(m.get("events", []))
                     if e.get("kind") == "approved" and (e.get("detail") or {}).get("issues")), None)

    def progress(self, installation, repo: str, issues, state: str, digests=None) -> list[dict]:
        """Where each approved task stands, read live from the repository:
        building, being reviewed and tested, waiting for a person, merged, or
        held (changed since approval, or no longer eligible)."""
        from .handover import task_digest
        from .mission_records import ineligible
        try:
            reader = self._broker.reader(installation, repo)
        except Exception:
            return [{"issue": n, "status": "unknown", "detail": "GitHub could not be read"}
                    for n in issues]
        base, owner = reader.repo_path(repo), repo.split("/")[0]
        out = []
        for n in issues[:20]:
            try:
                issue = reader.get(f"{base}/issues/{int(n)}") or {}
                prs = reader.get(f"{base}/pulls?state=all&per_page=5&head="
                                 f"{owner}:agent/issue-{int(n)}") or []
            except Exception:
                out.append({"issue": n, "status": "unknown", "detail": "GitHub could not be read"})
                continue
            labels = {(lb or {}).get("name") for lb in issue.get("labels") or []}
            pr = prs[0] if prs else None
            if pr and pr.get("merged_at"):
                status = "merged"
            elif "needs-human" in labels:
                status = "needs_you"
            elif pr and pr.get("state") == "open" and not pr.get("draft"):
                status = "waiting_for_merge"
            elif pr and pr.get("state") == "open":
                status = "reviewing"
            elif issue.get("state") == "closed":
                status = "closed"
            else:
                status = "building" if state == ACTIVE else "not_started"
            detail = None
            if status in ("building", "not_started"):
                want = (digests or {}).get(str(int(n)))
                detail = ineligible(issue) or (
                    "changed since approval: plan and approve it again"
                    if want and task_digest(repo, issue) != want else None)
                if detail:
                    status = "held"
            out.append({"issue": int(n), "title": str(issue.get("title") or "")[:200],
                        "status": status, "detail": detail,
                        "pr": {"number": pr["number"], "url": pr.get("html_url")} if pr else None})
        return out

    # -- operator actions ----------------------------------------------------
    def _need_app(self):
        if self.app is None:
            raise MissionsError("The Ledger's Lab GitHub App is not configured on this host "
                                "(LEDGERSLAB_APP_ID and LEDGERSLAB_APP_PRIVATE_KEY).")

    def sync(self, actor: str) -> dict:
        """Re-read which customers installed the App and which repositories
        they chose. GitHub reads only."""
        self._need_app()
        with self._lock:
            counts = self.registry.sync(self.app)
        self._log("missions.connections_synced", dict(counts))
        return counts

    def plan(self, installation, repository: str, text: str, actor: str, max_tasks: int = 10) -> dict:
        self._need_app()
        text = str(text or "").strip()
        if not text:
            raise MissionsError("Say what the mission is, for example: clear the pull request "
                                "backlog, then build the next feature.", 400)
        iid = installation or self.registry.installation_for(repository)
        client = self._broker.reader(iid, repository)  # checks the registry first
        result = self._submit(client, self.registry, iid, repository, text[:4000], actor=actor,
                              state_root=self.root, max_tasks=max(1, min(int(max_tasks), 50)))
        plan = result["plan"]
        self._log("missions.planned", {"tasks": len(plan.get("tasks", [])),
                                       "clarifications": len(plan.get("clarifications", []))})
        stored = self._store(iid).get(result["mission"]) or {}
        return {"mission": result["mission"], "installation": iid, "state": stored.get("state"),
                "plan": plan, "estimate": estimate(plan), "execution": EXECUTION_NOTE}


    # -- connect GitHub ------------------------------------------------------
    DETAILS_SECONDS = 60.0

    def _repo_details(self, iid: int) -> dict | None:
        """GitHub's own details (language, last push, default branch) for the
        repositories one installation shared, cached for a minute. None when
        GitHub can't be read: the page then shows names only, never a guess."""
        now = self.clock()
        hit = self._details.get(iid)
        if hit and now - hit[0] <= self.DETAILS_SECONDS:
            return hit[1]
        try:
            repos = self.app.installation_repositories(self._broker._installation(iid))
        except Exception:
            return None
        found = {}
        for r in repos or []:
            name = str(r.get("full_name") or "").lower()
            if name:
                found[name] = {"language": r.get("language") or None,
                               "pushed_at": r.get("pushed_at") or None,
                               "default_branch": r.get("default_branch") or None,
                               "private": bool(r.get("private"))}
        self._details[iid] = (now, found)
        return found

    def repositories(self) -> dict:
        """The Connect GitHub page: each active installation, the repositories
        its owner shared with the App on GitHub, and whether each one is
        connected to the agents (its project switched on). GitHub reads only."""
        out = []
        for t in self.registry.tenants():
            if not t.active:
                continue
            details = self._repo_details(t.installation_id) if self._broker is not None else None
            settings = settings_for(self.root, t.installation_id)
            login = t.account_login if LOGIN.fullmatch(t.account_login or "") else None
            manage = None
            if login:
                manage = (f"https://github.com/organizations/{login}/settings/installations/"
                          f"{t.installation_id}" if t.account_type == "Organization"
                          else f"https://github.com/settings/installations/{t.installation_id}")
            rows = []
            for repo in t.repositories:
                s = settings.get(repo)
                d = (details or {}).get(repo.lower(), {})
                rows.append({"repository": repo, "connected": bool(s.get("enabled")),
                             "paused": bool(s.get("paused")), "base_branch": s.get("base_branch"),
                             "test_command": s.get("test_command"), **{
                                 k: d.get(k) for k in ("language", "pushed_at", "default_branch",
                                                       "private")}})
            out.append({"installation": t.installation_id, "account": t.account_login,
                        "account_type": t.account_type, "manage_url": manage,
                        "details": "ok" if details is not None else "unavailable",
                        "repositories": rows})
        inactive = sum(1 for t in self.registry.tenants() if not t.active)
        return {"app": "configured" if self.app is not None else "not configured",
                "install_url": self.install_url, "installations": out, "inactive": inactive}

    def connect(self, items, actor: str) -> dict:
        """Connect the chosen repositories to the agents and disconnect the
        ones the operator unticked. Each must be one the customer shared on
        GitHub. Every item is checked before anything is saved. Connections are
        saved first; then each disconnection, which stops that project's
        missions as Remove does. A disconnection the runner can't confirm is
        reported per repository, never hidden. Connecting never unpauses."""
        if not isinstance(items, list) or not items or len(items) > 200:
            raise MissionsError("Choose the repositories to connect.", 400)
        planned, seen = [], set()
        for it in items:
            if not isinstance(it, dict):
                raise MissionsError("Choose the repositories to connect.", 400)
            iid, repo = int(it.get("installation")), str(it.get("repository") or "")
            if (iid, repo.lower()) in seen:
                raise MissionsError(f"{repo} is listed twice.", 400)
            seen.add((iid, repo.lower()))
            self.registry.authorise(iid, repo)          # only repositories shared on GitHub
            before = settings_for(self.root, iid).get(repo)
            if it.get("connect") is True:
                # Only the fields sent are changed: a missing one keeps its value.
                sent = {k: it.get(k) for k in ("base_branch", "test_command") if k in it}
                try:
                    changes = validate(sent)
                except SettingsError as exc:
                    raise MissionsError(f"{repo}: {exc}", 400) from None
                changes["enabled"] = True
                planned.append((iid, repo, changes, not before.get("enabled")))
            elif it.get("connect") is False and before.get("enabled"):
                planned.append((iid, repo, {"enabled": False}, False))
        planned.sort(key=lambda x: not x[2]["enabled"])  # connections first
        added = removed = 0
        failed = []
        for iid, repo, changes, new in planned:
            if changes["enabled"]:
                self.set_project(iid, repo, changes, actor)
                added += 1 if new else 0
                continue
            try:
                self.set_project(iid, repo, changes, actor)
                removed += 1
            except MissionsError as exc:
                # Switched off, but a running mission's stop didn't reach the runner.
                failed.append({"repository": repo, "error": str(exc)})
        connected = sum(1 for t in self.registry.tenants() if t.active for r in t.repositories
                        if settings_for(self.root, t.installation_id).get(r).get("enabled"))
        self._log("projects.connected", {"added": added, "removed": removed,
                                         "stop_failed": len(failed)})
        out = {"added": added, "removed": removed, "connected": connected}
        if failed:
            out["failed"] = failed
        return out

    def suggestions(self, installation, repository: str) -> dict:
        """What Quadrahelm suggests starting with on a connected repository: the
        plan a mission would make, read from GitHub and not stored as a
        mission. No model runs and nothing is written to GitHub (the
        repository's profile is cached in the tenant's own directory). One
        read per repository a minute at most; nothing starts until Start."""
        self._need_app()
        iid = installation or self.registry.installation_for(repository)
        client = self._broker.reader(iid, repository)  # checks the registry first
        cache_key = (int(iid), repository.lower())
        hit = self._suggested.get(cache_key)
        if hit and self.clock() - hit[0] <= self.DETAILS_SECONDS:
            read_at, plan = hit
        else:
            read_at = self.clock()
            plan = self._preview(client, self.registry, iid, repository, SUGGEST_TEXT,
                                 state_root=self.root, max_tasks=SUGGEST_MAX)
            self._suggested[cache_key] = (read_at, plan)
        caps = {t["id"]: t["max_usd"] for t in estimate(plan)["per_task"]}
        s = settings_for(self.root, iid).get(repository)
        tasks = [{"kind": t.get("kind"), "ref": t.get("ref"), "title": t.get("title") or "",
                  "reason": t.get("reason") or "", "max_usd": caps.get(t.get("id"))}
                 for t in plan.get("tasks", [])]
        return {"installation": iid, "repository": repository.lower(), "read_at": read_at,
                "tasks": tasks, "writes_allowed": bool(plan.get("writes_allowed")),
                "governance_gaps": list(plan.get("governance_gaps") or []),
                "clarifications": list(plan.get("clarifications") or []),
                "weekly_usd": s.get("weekly_usd"), "start_blocked": ready_to_start(s),
                "runner": self.executor is not None}

    def start_suggested(self, installation, repository: str, picks, actor: str) -> dict:
        """Start the suggestions the operator ticked: plan the same mission
        again (so it reflects GitHub now), check it still holds exactly those
        tasks, then approve them like Go on a mission."""
        if not isinstance(picks, list) or not picks or len(picks) > SUGGEST_MAX:
            raise MissionsError("Choose one or more of the suggested tasks.", 400)
        iid = installation or self.registry.installation_for(repository)
        self.registry.authorise(iid, repository)
        why = ready_to_start(settings_for(self.root, iid).get(repository))
        if why:
            raise MissionsError(why, 409)
        if self.executor is None:
            raise MissionsError(NO_RUNNER.replace(" The mission stays planned; press Go once it is.",
                                                  ""), 503)
        want = set()
        for p in picks:
            if not isinstance(p, dict):
                raise MissionsError("Choose one or more of the suggested tasks.", 400)
            ref = p.get("ref")
            want.add((str(p.get("kind") or ""), None if ref is None else int(ref)))
        self._suggested.pop((int(iid), repository.lower()), None)
        result = self.plan(iid, repository, SUGGEST_TEXT, actor, max_tasks=SUGGEST_MAX)
        ids = [t["id"] for t in result["plan"].get("tasks", [])
               if (t.get("kind"), t.get("ref")) in want]
        if len(ids) != len(want):
            # Leave nothing half-made: the fresh plan is stopped, not kept waiting.
            self._store(result["installation"]).set_state(result["mission"], "stopped", actor)
            raise MissionsError(CHANGED, 409)
        try:
            return self.start(result["installation"], result["mission"], ids, actor)
        except MissionsError:
            # Refused before anything was sent (open questions, a repository
            # not ready for writes): don't leave a stray planned mission behind.
            m = self._store(result["installation"]).get(result["mission"]) or {}
            if m.get("state") == PLANNED and not any(
                    e.get("kind") in ("approved", "send_failed") for e in m.get("events", [])):
                self._store(result["installation"]).set_state(result["mission"], "stopped", actor)
            raise

    # -- projects ------------------------------------------------------------
    def projects(self) -> list[dict]:
        """Every repository a connected installation authorised, with its settings
        and mission counts. Operator only (the route checks)."""
        out = []
        for t in self.registry.tenants():
            settings = settings_for(self.root, t.installation_id)
            missions = self._store(t.installation_id).list()
            for repo in t.repositories:
                s = settings.get(repo)
                mine = [m for m in missions if m["repository"] == repo]
                keys = [f"{repo}#{int(n)}" for m in mine if m["state"] == ACTIVE
                        for n in (self._approved_issues(t.installation_id, m["id"]) or [])]
                led = self._ledger(keys, repo)
                waiting = sum(1 for v in led["tasks"].values()
                              if v.get("needs_human") or v.get("stage") == "merge:ready")
                out.append({"spent_week_usd": led["week_usd"], "needs_you": waiting, "tasks": len(keys),
                            "installation": t.installation_id, "account": t.account_login,
                            "connection": t.status, "repository": repo, "settings": s,
                            "blocked": None if t.active else "The GitHub connection is not active.",
                            "start_blocked": ready_to_start(s) if t.active else
                            "The GitHub connection is not active.",
                            "missions": len(mine),
                            "active": sum(1 for m in mine if m["state"] == ACTIVE)})
        return out

    def set_project(self, installation, repository: str, changes: dict, actor: str) -> dict:
        iid = installation or self.registry.installation_for(repository)
        self.registry.authorise(iid, repository)       # only a repository the customer chose
        try:
            saved = settings_for(self.root, iid).update(repository, changes, actor)
        except SettingsError as exc:
            raise MissionsError(str(exc), 400) from None
        self._log("projects.settings_changed", {"fields": sorted(changes or {})})
        if saved.get("paused") or not saved.get("enabled"):
            # Pausing or switching off reaches the runner: every running
            # mission on the project gets a signed stop record.
            for m in self._store(iid).list():
                if m["repository"] == repository.lower() and m["state"] in (PLANNED, ACTIVE) \
                        and any(e.get("kind") in ("approved", "send_failed")
                                for e in (self._store(iid).get(m["id"]) or {}).get("events", [])):
                    self.stop(iid, m["id"], actor)
        return saved

    def start(self, installation, mission_id: str, task_ids, actor: str) -> dict:
        """The operator approves a planned mission (all or some of its tasks).
        Checks the connection, the project's settings and the plan's own gates;
        records the approval in the mission's append-only history and marks it
        active. Nothing is written to the repository here: the multi-project
        runner picks approved missions up once it is switched on (#107)."""
        if self.registry.tenant(installation) is None:
            raise MissionsError("no such mission", 404)
        store = self._store(installation)
        m = self.get(installation, mission_id)
        if m is None:
            raise MissionsError("no such mission", 404)
        repo = m["repository"]
        self.registry.authorise(installation, repo)
        if m["state"] != PLANNED:
            raise MissionsError(f"This mission is {m['state']}; only a planned mission can start.", 409)
        why = ready_to_start(settings_for(self.root, installation).get(repo))
        if why:
            raise MissionsError(why, 409)
        plan = m["plan"]
        if plan.get("clarifications"):
            raise MissionsError("Answer the plan's open questions first: "
                                + "; ".join(plan["clarifications"])[:300], 409)
        if not plan.get("writes_allowed"):
            raise MissionsError("This repository isn't ready for agents to write to it: "
                                + ", ".join(plan.get("governance_gaps") or ["see the plan"])[:300], 409)
        known = {t["id"] for t in plan.get("tasks", [])}
        chosen = [str(t) for t in (task_ids or known)]
        if not chosen or not set(chosen) <= known:
            raise MissionsError("Choose one or more of the plan's tasks.", 400)
        picked = {"tasks": [t for t in plan["tasks"] if t["id"] in chosen]}
        est = estimate(picked)
        settings = settings_for(self.root, installation).get(repo)
        if self.executor is None:
            raise MissionsError(NO_RUNNER, 503)     # stays planned: Go works once it's on
        if any(e.get("kind") == "send_failed" for e in m.get("events", [])):
            # The earlier send may have reached GitHub. The runner keeps the
            # first approval for an id, so a new Go under it could differ.
            raise MissionsError("An earlier Go for this mission may have reached the runner. Stop "
                                "it, then plan the mission again to start afresh.", 409)
        # Read, check and fingerprint each task now, so the runner builds
        # exactly what the operator approved; checked again before any write.
        record = self._approval(installation, repo, mission_id, plan, picked["tasks"],
                                settings, actor)
        try:
            self.executor.publish(record)
        except Exception as exc:
            # It may have reached GitHub (a timeout after the write): withdraw it.
            store.record(mission_id, actor, "send_failed", error=type(exc).__name__)
            try:
                self.executor.publish({"kind": "stopped", "mission": mission_id, "actor": actor})
                store.set_state(mission_id, "stopped", actor)
                msg = ("Sending the approval failed, so it was withdrawn and nothing will run. "
                       "Plan the mission again to start afresh.")
            except Exception:
                msg = ("Sending the approval failed, and it may have reached the runner. Press "
                       "Stop on this mission, then plan it again.")
            raise MissionsError(msg, 502) from None
        store.record(mission_id, actor, "approved", tasks=sorted(chosen), max_usd=est["max_usd"],
                     issues=[t["issue"] for t in record["tasks"]],
                     digests={str(t["issue"]): t["digest"] for t in record["tasks"]},
                     skipped=record.pop("_skipped", []), sent=True)
        store.set_state(mission_id, ACTIVE, actor)
        self._log("missions.approved", {"tasks": len(record["tasks"])})
        return {"mission": mission_id, "state": ACTIVE, "tasks": sorted(chosen),
                "estimate": est, "execution": SENT_NOTE,
                "skipped": self._approved_detail(installation, mission_id, "skipped") or []}

    def _approved_detail(self, installation, mission_id, field):
        m = self._store(installation).get(mission_id) or {}
        return next(((e.get("detail") or {}).get(field) for e in reversed(m.get("events", []))
                     if e.get("kind") == "approved"), None)

    def _approval(self, installation, repo, mission_id, plan, tasks, settings, actor) -> dict:
        """The signed record's contents, after the same checks the runner
        makes: a base branch it accepts (never staging), rules it accepts,
        and only eligible issues. Anything the runner would refuse every hour
        is refused here, with the reason."""
        from urllib.parse import quote
        from .github_app import AppAuthError
        from .handover import task_digest
        from .mission_records import ineligible
        from .pilot_gates import verify_branch_rules
        from .projects import Project
        if self._broker is None:
            raise MissionsError("The GitHub App isn't configured on this host.", 503)
        reader = self._broker.reader(installation, repo)
        base = reader.repo_path(repo)
        branch = settings.get("base_branch") or plan.get("development_branch") or plan.get("default_branch")
        if not branch:
            raise MissionsError("Set the branch agents open pull requests against.", 409)
        if branch.lower() == "staging":
            raise MissionsError("Agents never merge, so they can't target a branch named staging "
                                "(Ledger's Lab merges its own work there). Choose another branch.", 409)
        rules = reader.get(f"{base}/rules/branches/{quote(branch, safe='')}") or []
        checks = sorted({c["context"] for r in rules if r.get("type") == "required_status_checks"
                         for c in (r.get("parameters") or {}).get("required_status_checks", [])
                         if c.get("context")})
        if not checks:
            raise MissionsError(f"Protect {branch} with required checks first, so every change "
                                "is tested before a person merges it.", 409)

        class _Repo:          # verify_branch_rules reads through gh.base and gh.get
            def __init__(self):
                self.base, self.get = base, reader.get
        try:
            verify_branch_rules(_Repo(), Project(repo, branch, frozenset(checks), None, None))
        except (AppAuthError, KeyError, TypeError) as exc:
            raise MissionsError(
                f"{branch} isn't protected the way agents need: a ruleset (not classic branch "
                "protection) that requires a person's approval of the latest push, dismisses stale "
                "approvals, requires checks from GitHub Actions, and lets nobody bypass it. "
                f"({str(exc)[:120]})", 409) from None
        weekly = float(settings["weekly_usd"])
        caps = {t.get("id"): min(KIND_CAP.get(t.get("kind"), TASK_BUDGETS["medium"]), weekly)
                for t in tasks}
        out, skipped = [], []
        for t in tasks:
            if not isinstance(t.get("ref"), int) or t["ref"] <= 0:
                skipped.append({"task": t.get("id"), "why": "not a GitHub issue"})
                continue
            issue = reader.get(f"{base}/issues/{t['ref']}") or {}
            why = ineligible(issue)
            if why:
                skipped.append({"task": t.get("id"), "issue": t["ref"], "why": why})
                continue
            out.append({"issue": issue["number"], "digest": task_digest(repo, issue),
                        "author_id": issue["user"]["id"], "cap_usd": caps[t.get("id")]})
        if not out:
            raise MissionsError("None of the chosen tasks can be built by the agents: "
                                + "; ".join(f"#{s.get('issue', '?')} {s['why']}" for s in skipped)[:300],
                                409)
        return {"kind": "approved", "mission": mission_id, "installation": int(installation),
                "repository": repo, "base_branch": branch, "checks": checks,
                "weekly_usd": weekly, "tasks": out,
                "test_command": settings.get("test_command"), "actor": actor, "_skipped": skipped}

    def stop(self, installation, mission_id: str, actor: str) -> dict:
        """Stop one mission. Finished work stays as open pull requests."""
        m = self.get(installation, mission_id)
        if m is None:
            raise MissionsError("no such mission", 404)
        if m["state"] in (PLANNED, ACTIVE):
            # Any approval that may have reached the runner gets a signed stop:
            # sent, or attempted and failed (possibly after GitHub wrote it).
            sent = any(e.get("kind") in ("approved", "send_failed") for e in m.get("events", []))
            if sent:
                # The signed stop goes first: the mission shows stopped only
                # once the runner can see it. On failure it stays active and
                # Stop can be pressed again.
                if self.executor is None:
                    raise MissionsError("The mission runner can't be reached from this host, so "
                                        "the stop wasn't sent. Use the emergency stop.", 503)
                try:
                    self.executor.publish({"kind": "stopped", "mission": mission_id, "actor": actor})
                except Exception as exc:
                    self._store(installation).record(mission_id, actor, "stop_send_failed",
                                                     error=type(exc).__name__)
                    raise MissionsError("Sending the stop to the runner failed, so the mission is "
                                        "still running. Press Stop again.", 502) from None
            self._store(installation).set_state(mission_id, "stopped", actor)
            self._log("missions.stopped", {"missions": 1})
        return {"mission": mission_id, "state": "stopped"}

    # -- the runner's own record, as pushed to the Tower ---------------------
    def _ledger(self, keys: list[str], repo_prefix: str | None = None) -> dict:
        """Read-only view of the Tower's ledger: stage, spend and the latest
        agent per task key (``owner/repo#N``), and the repository's spend this
        week. Missing or unreadable: an empty answer, never a guess."""
        out = {"tasks": {}, "week_usd": None}
        if not self.ledger or not Path(self.ledger).is_file():
            return out
        import sqlite3
        try:
            db = sqlite3.connect(f"file:{Path(self.ledger).resolve()}?mode=ro", uri=True)
            db.row_factory = sqlite3.Row
            for k in keys:
                t = db.execute("SELECT stage, needs_human FROM tasks WHERE key=?", (k,)).fetchone()
                usd = db.execute("SELECT COALESCE(SUM(COALESCE(actual_usd, reserved_usd)),0) "
                                 "FROM spend WHERE task=?", (k,)).fetchone()[0]
                last = db.execute("SELECT vendor, stage FROM touches WHERE key=? ORDER BY ts DESC "
                                  "LIMIT 1", (k,)).fetchone()
                out["tasks"][k] = {"stage": t["stage"] if t else None,
                                   "needs_human": bool(t and t["needs_human"]),
                                   "spend_usd": round(float(usd or 0), 4),
                                   "vendor": last["vendor"] if last else None}
            if repo_prefix:
                out["week_usd"] = round(float(db.execute(
                    "SELECT COALESCE(SUM(COALESCE(actual_usd, reserved_usd)),0) FROM spend "
                    "WHERE substr(task, 1, ?) = ? AND ts > ?",
                    (len(repo_prefix) + 1, repo_prefix + "#", self.clock() - 7 * 86400)
                ).fetchone()[0] or 0), 4)
            db.close()
        except sqlite3.Error:
            return {"tasks": {}, "week_usd": None}
        return out

    def lessons(self, installation, repo: str, issues) -> list[dict]:
        """Lessons the runner recorded for these tasks on the repository's own
        ``ll-memory`` issue. Untrusted text, shown as recorded; a lesson guides
        agents only after a person confirms it on GitHub (thumbs-up)."""
        import base64
        import json as _json
        from .memory import ENVELOPE, LABEL
        if self._broker is None or not self.app_slug:
            return []
        try:
            reader = self._broker.reader(installation, repo)
            base = reader.repo_path(repo)
            vols = reader.get(f"{base}/issues?labels={LABEL}&state=all&per_page=5") or []
            out, wanted = [], {int(n) for n in issues}
            for vol in vols[:5]:
                for c in reader.get(f"{base}/issues/{vol['number']}/comments?per_page=100") or []:
                    if (c.get("user") or {}).get("login") != self.app_slug + "[bot]":
                        continue
                    m = ENVELOPE.search(c.get("body") or "")
                    if not m:
                        continue
                    data = _json.loads(base64.urlsafe_b64decode(m.group(1) + "=" * (-len(m.group(1)) % 4)))
                    if int((data.get("evidence") or {}).get("issue") or 0) in wanted:
                        out.append({"text": str(data.get("text") or "")[:500],
                                    "kind": str(data.get("kind") or "")[:20]})
            return out[:5]
        except Exception:
            return []

    def suggest(self, installation, repository: str, actor: str) -> dict:
        """Agents propose tasks (when the project allows it): a plan like any
        other, which does nothing until the operator presses Go."""
        iid = installation or self.registry.installation_for(repository)
        self.registry.authorise(iid, repository)
        if not settings_for(self.root, iid).get(repository).get("propose_tasks"):
            raise MissionsError("Switch on \"Agents may propose tasks\" for this project first.", 409)
        return self.plan(iid, repository, SUGGEST_TEXT, actor)

    def remove(self, installation, repository: str, actor: str) -> dict:
        """Take a project away from the agents: switched off, paused, and every
        running mission on it stopped. Uninstalling the App is on GitHub."""
        iid = installation or self.registry.installation_for(repository)
        self.registry.authorise(iid, repository)
        saved = settings_for(self.root, iid).update(repository, {"enabled": False, "paused": True},
                                                    actor)
        stopped = 0
        for m in self._store(iid).list():
            if m["repository"] == repository.lower() and m["state"] in (PLANNED, ACTIVE):
                self.stop(iid, m["id"], actor)
                stopped += 1
        self._log("projects.removed", {"missions_stopped": stopped})
        return {"settings": saved, "missions_stopped": stopped}

    def stop_all(self, actor: str) -> int:
        """Emergency stop for every tenant's planned and active missions."""
        stopped, failed = 0, 0
        for t, store in self._stores():
            for m in store.list():
                if m["state"] not in (PLANNED, ACTIVE):
                    continue
                try:      # each running mission gets its signed stop record
                    self.stop(t.installation_id, m["id"], actor)
                    stopped += 1
                except MissionsError:
                    failed += 1
        if stopped:
            self._log("missions.stopped", {"missions": stopped})
        if failed:
            raise RuntimeError(f"{failed} mission stop(s) could not be sent to the runner")
        return stopped

    def _log(self, kind, data):
        if self.events is not None:
            self.events.add(f"missions:{secrets.token_hex(8)}", self.clock(), kind, data)


def from_env(events=None, env=os.environ):
    """Missions for the Tower, or None when JARVIS_MISSIONS=off. The App is
    optional: without it Quadrahelm shows connections as not configured."""
    if env.get("JARVIS_MISSIONS", "on").lower() in ("off", "0", "false"):
        return None
    from .github_app import GitHubApp
    from .tenancy import registry_from_env
    root = env.get("LEDGERSLAB_TENANT_ROOT") or ".ledgerslab"
    Path(root).mkdir(parents=True, exist_ok=True, mode=0o700)
    app_id = env.get("LEDGERSLAB_APP_ID") or ""
    key = env.get("LEDGERSLAB_APP_PRIVATE_KEY") or ""
    app = GitHubApp(app_id, key) if app_id and key else None
    from .mission_records import publisher_from_env
    from .providers import urllib_transport
    return Missions(registry_from_env(env), root, app=app, events=events,
                    app_slug=env.get("LEDGERSLAB_APP_SLUG"),
                    executor=publisher_from_env(env, urllib_transport))


__all__ = ["steps_for", "Missions", "MissionsError", "EXECUTION_NOTE", "NO_RUNNER", "SENT_NOTE", "estimate", "from_env",
           "TenantError"]
