"""Automatic understanding of a newly connected repository.

Given a read-only, repository-scoped client, ``discover`` builds a
``RepoProfile``: languages and frameworks, instruction files (AGENTS.md and
equivalents), development and production branches, branch protection,
required checks, test commands, the label conventions that say whose turn it
is, stop switches and holds, open work and active claims, dependency and
security files, and the governance gaps that must be closed by a human before
consequential writes.

Nothing here is specific to one customer. Repository text is untrusted: it is
only used to *propose* facts (a branch name, a label, a command) that are then
checked against the repository's real structure, and it can only make the
profile stricter, never grant a permission.
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from urllib.parse import quote

from .github_app import AppAuthError

INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md", ".claude/CLAUDE.md", "GEMINI.md",
                     "CONTRIBUTING.md", "docs/CONTRIBUTING.md", ".github/CONTRIBUTING.md",
                     ".github/copilot-instructions.md", ".cursorrules", ".cursor/BUGBOT.md",
                     ".github/pull_request_template.md")
SECURITY_FILES = ("SECURITY.md", ".github/SECURITY.md", ".github/CODEOWNERS", "CODEOWNERS",
                  ".github/dependabot.yml")
DEPENDENCY_FILES = {"requirements.txt": "pip", "pyproject.toml": "python", "poetry.lock": "poetry",
                    "uv.lock": "uv", "Pipfile": "pipenv", "package.json": "npm",
                    "package-lock.json": "npm", "pnpm-lock.yaml": "pnpm", "yarn.lock": "yarn",
                    "go.mod": "go", "Cargo.toml": "cargo", "Gemfile": "bundler",
                    "composer.json": "composer", "pom.xml": "maven", "build.gradle": "gradle"}
FRAMEWORK_MARKERS = {"manage.py": "Django", "next.config.js": "Next.js", "next.config.ts": "Next.js",
                     "angular.json": "Angular", "vite.config.ts": "Vite", "vite.config.js": "Vite",
                     "Dockerfile": "Docker", "docker-compose.yml": "Docker Compose",
                     "render.yaml": "Render", "netlify.toml": "Netlify", "conftest.py": "pytest",
                     "pytest.ini": "pytest", "alembic.ini": "Alembic", "tsconfig.json": "TypeScript"}
BRANCH = r"([A-Za-z0-9._/-]{1,100})"
BASE_PATTERNS = (
    re.compile(r"\bPRs?\s+(?:in)?to\s+`" + BRANCH + "`", re.I),
    re.compile(r"\bpull requests?\s+(?:in)?to\s+`" + BRANCH + "`", re.I),
    re.compile(r"\b(?:development|dev|integration)\s+(?:base|branch)[^`\n]{0,20}`" + BRANCH + "`", re.I),
    re.compile(r"\btarget(?:s|ing)?\s+(?:the\s+)?`" + BRANCH + r"`(?:\s+branch)?", re.I),
    re.compile(r"\bbase(?:\s+branch)?\s*[:=]\s*`" + BRANCH + "`", re.I),
    re.compile(r"\b(?:agent\s+)?work\s+merges?\s+into\s+`" + BRANCH + "`", re.I),
)
NEVER_PUSH = re.compile(r"\bnever\s+push\s+to\s+((?:`[^`]+`(?:\s*,\s*|\s+or\s+|\s+and\s+)?)+)", re.I)
TEST_TOOLS = re.compile(r"\b(pytest|npm (?:run )?test|pnpm test|yarn test|go test|cargo test|"
                        r"make test|tox|mvn test|gradle test|bundle exec rspec)\b")
FENCE = re.compile(r"```[a-z]*\n(.*?)```", re.S)
MD_REF = re.compile(r"`((?:docs|\.github)/[A-Za-z0-9._/-]+\.md)`")
MAX_EXTRA_DOCS = 8


@dataclass
class Gap:
    item: str
    blocks: str  # "writes" (nothing consequential) or "merge" (no merges)
    question: str


@dataclass
class RepoProfile:
    repository: str
    default_branch: str
    development_branch: str | None = None
    development_branch_source: str = "unknown"
    production_branches: list = field(default_factory=list)
    forbidden_push_branches: list = field(default_factory=list)
    languages_pct: dict = field(default_factory=dict)
    frameworks: list = field(default_factory=list)
    dependency_managers: list = field(default_factory=list)
    instruction_files: list = field(default_factory=list)
    security_files: list = field(default_factory=list)
    rules_digest: str | None = None
    hard_rules: list = field(default_factory=list)
    test_commands: list = field(default_factory=list)
    development_branch_protected: bool | None = None
    required_reviews: int | None = None
    required_checks: list = field(default_factory=list)
    required_checks_source: str = "unknown"
    flow: str = "unknown"
    labels: dict = field(default_factory=dict)
    open_pull_requests: int = 0
    open_issues: int = 0
    active_claims: dict = field(default_factory=dict)
    stop_active: bool = False
    trunk_red: bool = False
    gaps: list = field(default_factory=list)

    @property
    def can_write(self) -> bool:
        return not any(g.blocks == "writes" for g in self.gaps)

    @property
    def can_merge(self) -> bool:
        return self.can_write and not self.gaps

    def as_dict(self) -> dict:
        d = asdict(self)
        d["can_write"], d["can_merge"] = self.can_write, self.can_merge
        return d


def _try(fn, default=None):
    try:
        return fn()
    except AppAuthError:
        return default


def _text(client, base, path, ref) -> str | None:
    return _try(lambda: client.get_text(f"{base}/contents/{quote(path)}?ref={quote(ref, safe='')}",
                                        "application/vnd.github.raw+json"))


def _pages(client, path, limit=5) -> list:
    out = []
    for page in range(1, limit + 1):
        sep = "&" if "?" in path else "?"
        batch = _try(lambda: client.get(f"{path}{sep}per_page=100&page={page}"), []) or []
        out.extend(batch)
        if len(batch) < 100:
            break
    return out


def classify_labels(names) -> dict:
    """Map a repository's labels onto generic workflow functions."""
    names = sorted({str(n) for n in names})
    low = {n: n.lower() for n in names}
    review = sorted((n for n in names if re.fullmatch(r"review[:-]\d", low[n])),
                    key=lambda n: int(n[-1]))
    return {
        "stop": [n for n in names if re.fullmatch(r"(team|all|agents?)[:-]stop", low[n])],
        "agent_stop_prefix": "stop:" if any(low[n].startswith("stop:") for n in names) else None,
        "hold": [n for n in names if low[n] in ("hold", "on-hold", "blocked", "do-not-merge", "wip")
                 or low[n].startswith("needs-") or low[n].endswith(":needed")],
        "trunk_red": [n for n in names if re.fullmatch(r"(trunk|main|build|ci)[:-]red", low[n])],
        "review_stages": review,
        "final": [n for n in names if re.fullmatch(r"[a-z0-9-]+:final|ready-to-merge", low[n])],
        "ready": [n for n in names if low[n] in ("ready", "dev:ready")],
        "building": [n for n in names if low[n] in ("building", "in-progress")],
        "claim_prefix": "working:" if any(low[n].startswith("working:") for n in names) else None,
        "agent_task": [n for n in names if low[n] == "agent-task"],
        "priority": [n for n in names if low[n] in ("priority", "p0", "urgent")],
    }


def _base_candidates(texts) -> Counter:
    found = Counter()
    for text in texts:
        for pat in BASE_PATTERNS:
            for m in pat.finditer(text):
                found[m.group(1).strip("/")] += 1
    return found


def _hard_rules(texts) -> list[str]:
    rules = []
    for text in texts:
        for line in text.splitlines():
            s = line.strip(" -*>\t")
            if re.match(r"(never|always|must|do not|don't)\b", s, re.I) or re.search(
                    r"\b(never|must not)\b", s, re.I):
                s = re.sub(r"\s+", " ", s)[:300]
                if s not in rules:
                    rules.append(s)
    return rules[:60]


def _test_commands(texts) -> list[str]:
    cmds = []
    for text in texts:
        for block in FENCE.findall(text):
            for line in block.splitlines():
                line = line.strip()
                if TEST_TOOLS.search(line) and line not in cmds and len(line) < 300:
                    cmds.append(line)
    return cmds[:6]


def _protection(client, base, branch) -> tuple[bool | None, list, int | None, str]:
    info = _try(lambda: client.get(f"{base}/branches/{quote(branch, safe='')}"), {}) or {}
    prot = info.get("protection") or {}
    checks = list((prot.get("required_status_checks") or {}).get("contexts") or [])
    reviews = None
    rules = _try(lambda: client.get(f"{base}/rules/branches/{quote(branch, safe='')}"), []) or []
    for rule in rules if isinstance(rules, list) else []:
        params = rule.get("parameters") or {}
        if rule.get("type") == "required_status_checks":
            checks += [c.get("context") for c in params.get("required_status_checks") or []
                       if c.get("context")]
        if rule.get("type") == "pull_request":
            reviews = max(reviews or 0, int(params.get("required_approving_review_count") or 0))
    protected = bool(info.get("protected")) or bool(rules) if info else None
    return protected, sorted(set(checks)), reviews, "branch protection" if checks else "none"


def discover(client, repository: str) -> RepoProfile:
    base = client.repo_path(repository)
    info = client.get(base)
    default = info["default_branch"]
    branches = {b.get("name") for b in _pages(client, f"{base}/branches")}
    branches.add(default)

    # Instruction files on the default branch first, then on the development
    # branch once known (it is usually where the current rules live).
    def read_instructions(ref):
        found = {}
        for path in INSTRUCTION_FILES:
            text = _text(client, base, path, ref)
            if text is not None:
                found[path] = text
        for ref_path in sorted({p for t in list(found.values()) for p in MD_REF.findall(t)}):
            if len(found) >= len(INSTRUCTION_FILES) + MAX_EXTRA_DOCS:
                break
            if ref_path not in found and re.search(r"(team|rule|engineering|contribut|agent|"
                                                   r"lesson|governance|review)", ref_path, re.I):
                text = _text(client, base, ref_path, ref)
                if text is not None:
                    found[ref_path] = text
        return found

    pulls = _pages(client, f"{base}/pulls?state=open")
    # Where the team actually sends pull requests: the rules usually live on
    # that branch even when the default branch is a bare production branch.
    pr_bases = Counter((p.get("base") or {}).get("ref") for p in pulls)
    docs = read_instructions(default)
    dev, source = None, "unknown"
    for ref in [default] + [b for b, _ in pr_bases.most_common(3) if b and b != default]:
        found = docs if ref == default else read_instructions(ref)
        for name, _ in _base_candidates(found.values()).most_common():
            if name in branches:
                dev, source = name, "instruction files"
                break
        if dev:
            break
    if dev and dev != default:
        docs = read_instructions(dev) or docs
        again = _base_candidates(docs.values())
        if again and again.most_common(1)[0][0] in branches:
            dev = again.most_common(1)[0][0]

    texts = list(docs.values())
    profile = RepoProfile(repository=repository, default_branch=default)
    profile.instruction_files = sorted(docs)
    profile.rules_digest = hashlib.sha256(
        "\n".join(f"{k}\n{docs[k]}" for k in sorted(docs)).encode()).hexdigest() if docs else None
    profile.hard_rules = _hard_rules(texts)
    profile.test_commands = _test_commands(texts)
    forbidden = []
    for text in texts:
        for m in NEVER_PUSH.finditer(text):
            forbidden += re.findall(r"`([^`]+)`", m.group(1))
    profile.forbidden_push_branches = sorted(set(forbidden))
    profile.production_branches = sorted({default, *[b for b in forbidden if b != dev]})

    if dev is None:
        prot, checks, reviews, _ = _protection(client, base, default)
        if prot and (checks or reviews):
            dev, source = default, "default branch (protected)"
    profile.development_branch, profile.development_branch_source = dev, source

    langs = _try(lambda: client.get(f"{base}/languages"), {}) or {}
    total = sum(langs.values()) or 1
    profile.languages_pct = {k: round(100 * v / total)
                             for k, v in sorted(langs.items(), key=lambda kv: -kv[1])[:8]}
    tree = _try(lambda: client.get(f"{base}/git/trees/{quote(dev or default, safe='')}"
                                   "?recursive=1"), {}) or {}
    paths = [e["path"] for e in tree.get("tree", []) if e.get("type") == "blob"]
    names = {p.rsplit("/", 1)[-1] for p in paths}
    profile.frameworks = sorted({v for k, v in FRAMEWORK_MARKERS.items() if k in names})
    profile.dependency_managers = sorted({v for k, v in DEPENDENCY_FILES.items() if k in names})
    profile.security_files = sorted(p for p in SECURITY_FILES if p in set(paths))
    workflows = [p for p in paths if p.startswith(".github/workflows/")
                 and p.endswith((".yml", ".yaml"))]

    if dev:
        prot, checks, reviews, csource = _protection(client, base, dev)
        profile.development_branch_protected = prot
        profile.required_reviews = reviews
        if not checks:
            head = (_try(lambda: client.get(f"{base}/branches/{quote(dev, safe='')}"), {})
                    or {}).get("commit", {}).get("sha")
            runs = (_try(lambda: client.get(f"{base}/commits/{head}/check-runs?per_page=100"),
                         {}) or {}).get("check_runs", []) if head else []
            checks = sorted({r["name"] for r in runs if r.get("name")})
            csource = "observed on development branch (not enforced)" if checks else "none"
        profile.required_checks, profile.required_checks_source = checks, csource

    labels = [lbl.get("name") for lbl in _pages(client, f"{base}/labels")]
    profile.labels = classify_labels(labels)
    if profile.labels["review_stages"]:
        profile.flow = "staged-pr-review"
    elif profile.labels["agent_task"] and profile.labels["ready"]:
        profile.flow = "issue-task"

    issues = [i for i in _pages(client, f"{base}/issues?state=open") if "pull_request" not in i]
    profile.open_pull_requests, profile.open_issues = len(pulls), len(issues)
    claims = Counter()
    prefix = profile.labels["claim_prefix"]
    for item in pulls + issues:
        for lbl in item.get("labels") or []:
            n = lbl.get("name", "")
            if prefix and n.startswith(prefix):
                claims[n[len(prefix):]] += 1
            elif n in profile.labels["building"]:
                claims["(building)"] += 1
    profile.active_claims = dict(claims)
    stop_names = set(profile.labels["stop"])
    profile.stop_active = any({lbl.get("name") for lbl in i.get("labels") or []} & stop_names
                              for i in issues)
    red = set(profile.labels["trunk_red"])
    profile.trunk_red = any({lbl.get("name") for lbl in i.get("labels") or []} & red
                            for i in issues)
    if dev:
        head = (_try(lambda: client.get(f"{base}/branches/{quote(dev, safe='')}"), {})
                or {}).get("commit", {}).get("sha")
        runs = (_try(lambda: client.get(f"{base}/commits/{head}/check-runs?per_page=100"),
                     {}) or {}).get("check_runs", []) if head else []
        failing = [r for r in runs if r.get("name") in profile.required_checks
                   and r.get("status") == "completed"
                   and r.get("conclusion") not in ("success", "neutral", "skipped")]
        profile.trunk_red = profile.trunk_red or bool(failing)

    gaps = []
    if not docs:
        gaps.append(Gap("instruction files", "writes",
                        "This repository has no AGENTS.md or equivalent. Which engineering rules "
                        "should agents follow?"))
    if not dev:
        gaps.append(Gap("development branch", "writes",
                        "Which branch should agent pull requests target?"))
    if not profile.required_checks and not profile.test_commands and not workflows:
        gaps.append(Gap("test requirements", "writes",
                        "No CI workflow or test command found. How should changes be verified?"))
    if dev and not profile.development_branch_protected:
        gaps.append(Gap("branch protection", "merge",
                        f"`{dev}` is not protected, so required checks are not enforced by "
                        "GitHub. Protect it, or confirm the checks agents must wait for."))
    elif dev and profile.required_checks_source != "branch protection":
        gaps.append(Gap("required checks", "merge",
                        f"`{dev}` has no required status checks. Which checks must pass?"))
    if profile.flow == "unknown":
        gaps.append(Gap("review flow", "merge",
                        "No review-stage or agent-task labels found. How are changes reviewed "
                        "and who merges?"))
    profile.gaps = gaps
    return profile
