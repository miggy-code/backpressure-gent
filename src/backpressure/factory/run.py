"""The feedback loop: agent, gate, reviewer, feedback, retry; then a branch and a PR.

The agent works in a separate clone of the source repo (not a worktree, which would share the source's
`.git`, hooks and config). The loop owns every git write the source repo sees: it pushes one branch back.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Protocol

from backpressure import gitdiff
from backpressure.factory import feedback
from backpressure.factory.agents import WITHHELD_ENV, Agent, AgentRun
from backpressure.report import Finding, Report
from backpressure.review.holdouts import HoldoutResult
from backpressure.review.schema import Review, Verdict
from backpressure.review.tools import Ledger
from backpressure.tamper import analyze

# Kept out of the loop's commits whatever the target repo's .gitignore says.
EXCLUDE = "__pycache__/\n.venv/\n.pytest_cache/\n.ruff_cache/\n.mypy_cache/\n.backpressure/\n"


class LoopError(RuntimeError):
    pass


class ReviewOutcome(Protocol):
    """The parts of `pipeline.Outcome` the loop reads."""

    verdict: Verdict | None
    markdown: str
    out_dir: Path
    spent_usd: str | None
    errors: list[str]
    review: Review | None
    ledger: Ledger | None
    holdouts: HoldoutResult | None


@dataclass(frozen=True)
class ReviewRequest:
    repo: str
    work: Path
    base_sha: str
    head_sha: str
    title: str
    body: str
    out_dir: Path
    # Blocking gate findings from earlier rounds that no longer fire. The agent may have fixed them or worked
    # around the gate (a new test under the old name), so the reviewer rules on which.
    cleared: tuple[Finding, ...] = ()


Reviewer = Callable[[ReviewRequest], ReviewOutcome]
Publisher = Callable[["Settings", str, str, bool], str]  # settings, branch, PR body, draft -> PR URL


@dataclass(frozen=True)
class Settings:
    task: str
    source: Path
    base_ref: str = "origin/main"
    repo: str | None = None  # OWNER/REPO; default from the source's origin URL
    rounds: int = 3
    max_usd: str = "0.25"  # per review
    budget: str = "1.00"  # all reviews in this loop
    agent_timeout: int = 1800
    open_pr: bool = True
    out: Path | None = None

    @property
    def title(self) -> str:
        first = next((line.strip().lstrip("#").strip() for line in self.task.splitlines() if line.strip()), "change")
        return first if len(first) <= 72 else first[:69].rstrip() + "..."


@dataclass
class Round:
    n: int
    agent_exit: int
    agent_seconds: float
    agent_timed_out: bool
    head_sha: str
    changed: bool
    gate_blocking: int
    gate_warnings: int
    reviewed: bool = False
    verdict: str | None = None
    spent_usd: str | None = None


@dataclass
class LoopResult:
    status: str  # converged | not_converged | closed | no_change | budget | review_failed
    branch: str
    out: Path
    rounds: list[Round] = field(default_factory=list)
    pr_url: str | None = None
    spent_usd: str = "0"

    @property
    def exit_code(self) -> int:
        return {"converged": 0, "review_failed": 2}.get(self.status, 1)


def run_loop(settings: Settings, agent: Agent, reviewer: Reviewer, publish: Publisher | None = None) -> LoopResult:
    source = settings.source.resolve()
    base_sha = _git(source, "rev-parse", "--verify", f"{settings.base_ref}^{{commit}}")
    repo = settings.repo or repo_name(source)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    slug = re.sub(r"[^a-z0-9]+", "-", settings.title.lower()).strip("-")[:40] or "change"
    branch = f"backpressure/{slug}-{stamp}"
    out = (settings.out or Path(".backpressure") / f"loop-{slug}-{stamp}").resolve()
    out.mkdir(parents=True, exist_ok=True)
    result = LoopResult("not_converged", branch, out)

    tmp = Path(tempfile.mkdtemp(prefix="backpressure-loop-"))
    work = tmp / "repo"
    try:
        _git(tmp, "clone", "--quiet", "--no-hardlinks", str(source), str(work))
        _git(work, "fetch", "--quiet", str(source), base_sha)
        _git(work, "checkout", "--quiet", "-b", branch, base_sha)
        for key in ("user.name", "user.email"):  # commit as the source repo's user, never a hostname guess
            _git(work, "config", key, _identity(source, key))
        trusted_config = (work / ".git" / "config").read_text()
        _reclaim(work, trusted_config)

        spent = Decimal(0)
        notes = ""  # feedback for the next round
        previous_blocking: set[tuple[str, str, str | None]] | None = None
        seen: dict[tuple[str, str, str | None], Finding] = {}  # every blocking gate finding so far
        last_review = ""
        message = ""
        for n in range(1, settings.rounds + 1):
            rdir = out / f"round-{n}"
            rdir.mkdir()
            prompt = build_prompt(settings.task, base_sha, n, notes)
            (rdir / "prompt.md").write_text(prompt)
            before = _git(work, "rev-parse", "HEAD")
            run = agent.run(work, prompt, rdir, settings.agent_timeout)
            _reclaim(work, trusted_config)
            message = run.message or message
            head = _commit(work, n)
            changed = head != before
            gate = Report(base_sha, head, analyze(gitdiff.changes(base_sha, head, str(work))))
            (rdir / "gate.json").write_text(gate.to_json() + "\n")
            rnd = _round(n, run, head, changed, gate)
            result.rounds.append(rnd)
            if changed:
                _git(work, "push", "--quiet", "--force", str(source), f"HEAD:refs/heads/{branch}")
            if head == base_sha or (not changed and n > 1):
                result.status = "no_change"
                break

            blocking = {(f.code, f.path, f.test) for f in gate.blocking}
            cleared = tuple(f for key, f in seen.items() if key not in blocking)
            seen.update({(f.code, f.path, f.test): f for f in gate.blocking})
            # Cheap checks first: new gate findings go straight back. The same findings twice running may be
            # an honest refactor, so the reviewer rules on them.
            if blocking and blocking != previous_blocking:
                previous_blocking = blocking
                notes = feedback.render(gate)
                (rdir / "feedback.md").write_text(notes)
                continue
            previous_blocking = blocking or None

            if spent + Decimal(settings.max_usd) > Decimal(settings.budget):
                result.status = "budget"
                break
            outcome = reviewer(ReviewRequest(repo, work, base_sha, head, settings.title, message, rdir / "review", cleared))
            spent += Decimal(outcome.spent_usd) if outcome.spent_usd else Decimal(settings.max_usd)
            rnd.reviewed, rnd.spent_usd = True, outcome.spent_usd
            last_review = outcome.markdown
            if outcome.verdict is None:
                rnd.verdict = None
                result.status = "review_failed"
                break
            rnd.verdict = outcome.verdict.value
            if outcome.verdict is Verdict.APPROVE:
                result.status = "converged"
                break
            if outcome.verdict is Verdict.CLOSE:
                result.status = "closed"
                break
            notes = feedback.render(gate, outcome.review, outcome.verdict, outcome.ledger, outcome.holdouts)
            (rdir / "feedback.md").write_text(notes)
        result.spent_usd = str(spent)

        body = summary(settings, result, last_review, message)
        (out / "summary.md").write_text(body)
        (out / "summary.json").write_text(json.dumps(_as_json(result), indent=2) + "\n")
        pushed = any(r.changed for r in result.rounds)
        if settings.open_pr and publish and pushed and result.status != "review_failed":
            result.pr_url = publish(settings, branch, body, result.status != "converged")
            (out / "summary.json").write_text(json.dumps(_as_json(result), indent=2) + "\n")
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def build_prompt(task: str, base_sha: str, n: int, notes: str) -> str:
    lines = [
        "Do this task in the git repository in the current directory.",
        "",
        "<task>",
        task.strip(),
        "</task>",
        "",
        "Rules:",
        "- Change the code to do the task, and run the repository's tests yourself before you finish.",
        "- Don't delete, skip or weaken tests, and don't edit test configuration, CI workflows or REVIEW.md to make checks pass. "
        "A gate compares your tests with the merge base, and a reviewer checks your work, including hidden tests you can't see.",
        "- Don't commit, push or open pull requests. The loop commits your changes.",
        "- End with a short description of the whole change and how you checked it, as you would write it in a pull request. "
        "The reviewer checks your claims.",
    ]
    if n > 1:
        lines += [
            "",
            f"## Round {n}: Backpressure sent the change back",
            "",
            f"Your earlier work is already in the working tree (`git diff {base_sha[:12]}` shows all of it). "
            "Fix the problems below without undoing the task, then end with an updated description of the whole change.",
            "",
            notes.strip(),
        ]
    return "\n".join(lines) + "\n"


def summary(settings: Settings, result: LoopResult, last_review: str, message: str) -> str:
    n = len(result.rounds)
    head = {
        "converged": f"converged in {n} round{'s' if n != 1 else ''}",
        "not_converged": f"not converged after {n} rounds; needs a human",
        "closed": "the reviewer closed the change; needs a human",
        "no_change": "stopped: the agent made no change",
        "budget": "stopped at the review budget; needs a human",
        "review_failed": "stopped: the review failed",
    }[result.status]
    lines = [
        f"## Backpressure loop: {head}",
        "",
        "**Task**",
        "",
        *(f"> {line}" if line else ">" for line in settings.task.strip().splitlines()),
        "",
        "| Round | Agent | Gate | Review | Spent |",
        "|---|---|---|---|---|",
    ]
    for r in result.rounds:
        agent = f"exit {r.agent_exit}" + (" (timed out)" if r.agent_timed_out else "") + f", {r.agent_seconds:.0f}s"
        gate = "✅ pass" if not r.gate_blocking else f"❌ {r.gate_blocking} blocking"
        review = (r.verdict or "failed").replace("_", " ") if r.reviewed else "skipped"
        lines.append(f"| {r.n} | {agent} | {gate} | {review} | {'$' + r.spent_usd if r.spent_usd else '-'} |")
    lines += ["", f"Reviews spent ${result.spent_usd} of the ${settings.budget} budget."]
    if message.strip():
        lines += ["", "### The agent's description", "", message.strip()]
    if last_review.strip():
        lines += ["", "### Last review", "", last_review.strip()]
    return "\n".join(lines) + "\n"


def repo_name(source: Path) -> str:
    """OWNER/REPO from the origin URL, else local/<folder>."""
    try:
        url = _git(source, "remote", "get-url", "origin")
    except LoopError:
        return f"local/{source.name}"
    if m := re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", url):
        return m[1]
    return f"local/{source.name}"


def _reclaim(work: Path, trusted_config: str) -> None:
    """Undo what the agent may have done to the clone's `.git` before the loop runs git there.

    The loop's git commands run outside the agent's sandbox, so repo config the agent writes (a clean filter,
    `gpg.program`, `url.*.insteadOf`) would run or redirect with the loop's network and credentials. A `.git`
    replaced by a file or symlink, or a planted `commondir`, would point the loop's commits at another repo.
    """
    gitdir = work / ".git"
    if gitdir.is_symlink() or not gitdir.is_dir():
        raise LoopError("the agent replaced the clone's git directory; stopping without touching it")
    (gitdir / "config").write_text(trusted_config)
    for planted in ("commondir", "info/attributes"):
        (gitdir / planted).unlink(missing_ok=True)
    (gitdir / "info").mkdir(exist_ok=True)
    (gitdir / "info" / "exclude").write_text(EXCLUDE)


def _identity(source: Path, key: str) -> str:
    try:
        return _git(source, "config", "--get", key)
    except LoopError:
        raise LoopError(f"set git {key} for {source} first; the loop commits each round as that user") from None


def _commit(work: Path, n: int) -> str:
    if _git(work, "status", "--porcelain"):
        _git(work, "add", "-A")
        _git(work, "commit", "--quiet", "--no-verify", "-m", f"chore(backpressure): round {n} changes")
    return _git(work, "rev-parse", "HEAD")


def _round(n: int, run: AgentRun, head: str, changed: bool, gate: Report) -> Round:
    return Round(n, run.exit_code, run.seconds, run.timed_out, head, changed, len(gate.blocking), len(gate.warnings))


def _as_json(result: LoopResult) -> dict[str, object]:
    data = asdict(result)
    data["out"] = str(result.out)
    return data


def _git(cwd: Path, *args: str) -> str:
    """git in the agent's clone or the source repo. The agent can write the clone's .git, so its hooks and
    fsmonitor never run, and git gets the same environment the agent does (no reviewer key, no GitHub token)."""
    argv = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args]
    env = {k: v for k, v in os.environ.items() if k not in WITHHELD_ENV}
    proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False, env=env)
    if proc.returncode != 0:
        raise LoopError(f"git {' '.join(args)} failed: {proc.stderr.strip()[-1000:]}")
    return proc.stdout.strip()


def local_reviewer(model: str, max_usd: str, holdouts_repo: str | None = None, holdouts_dir: Path | None = None) -> Reviewer:
    """The real reviewer on each round's local change. A holdouts repo is cloned for one review and deleted
    before the next agent run, so holdouts are never on disk while an agent runs."""
    from backpressure.review.pipeline import review_local  # the reviewer's dependencies load only when used

    def review(req: ReviewRequest) -> ReviewOutcome:
        holdouts_tmp = None
        root = holdouts_dir
        try:
            if holdouts_repo:
                holdouts_tmp = Path(tempfile.mkdtemp(prefix="backpressure-holdouts-"))
                clone = holdouts_tmp / "clone"  # laid out as OWNER/REPO/test_*.py
                _run(["gh", "repo", "clone", holdouts_repo, str(clone), "--", "--quiet", "--depth", "1"], "gh repo clone")
                root = clone
            return review_local(
                req.repo, req.work, req.base_sha, req.head_sha, req.title, req.body, req.out_dir,
                model=model, max_usd=max_usd, holdouts_root=root, holdout_names=False, cleared=req.cleared,
            )  # fmt: skip
        finally:
            if holdouts_tmp:
                shutil.rmtree(holdouts_tmp, ignore_errors=True)

    return review


def github_publisher(settings: Settings, branch: str, body: str, draft: bool) -> str:
    """Push the branch from the source repo to origin and open the PR (a draft when the loop did not converge)."""
    source = settings.source.resolve()
    repo = settings.repo or repo_name(source)
    base = settings.base_ref.removeprefix("origin/")
    _run(["git", "-C", str(source), "push", "--quiet", "origin", f"refs/heads/{branch}:refs/heads/{branch}"], "git push")
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
        fh.write(body)
    try:
        argv = ["gh", "pr", "create", "--repo", repo, "--base", base, "--head", branch, "--title", settings.title, "--body-file", fh.name]
        return _run(argv + (["--draft"] if draft else []), "gh pr create").strip().splitlines()[-1]
    finally:
        os.unlink(fh.name)


def _run(argv: list[str], what: str) -> str:
    proc = subprocess.run(argv, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise LoopError(f"{what} failed: {proc.stderr.strip()[-1000:]}")
    return proc.stdout
