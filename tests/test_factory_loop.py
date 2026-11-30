"""The feedback loop end to end on real temp git repos, with a scripted agent and a scripted reviewer."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from backpressure.factory.agents import AgentRun
from backpressure.factory.run import LoopError, ReviewRequest, Settings, run_loop
from backpressure.review.holdouts import HoldoutResult
from backpressure.review.schema import Review, Scorecard, Verdict
from backpressure.review.tools import Ledger

TESTS = "from app import cap\n\n\ndef test_cap():\n    assert cap(150) == 100\n\n\ndef test_under():\n    assert cap(50) == 50\n"
SECRET = "test_hidden_refund_rule"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def source(tmp_path: Path) -> Path:
    repo = tmp_path / "source"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    (repo / "app.py").write_text("def cap(x):\n    return x\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text(TESTS)
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "base")
    return repo


Step = Callable[[Path], str]  # edits the work tree, returns the agent's final message


class ScriptedAgent:
    name = "scripted"

    def __init__(self, *steps: Step) -> None:
        self.steps = list(steps)
        self.prompts: list[str] = []

    def run(self, workdir: Path, prompt: str, log_dir: Path, timeout: int) -> AgentRun:
        self.prompts.append(prompt)
        step = self.steps.pop(0) if self.steps else (lambda _: "")
        return AgentRun(step(workdir), 0, 1.0)


@dataclass
class FakeOutcome:
    verdict: Verdict | None
    markdown: str = "### Backpressure review\n"
    out_dir: Path = Path(".")
    spent_usd: str | None = "0.01"
    errors: list[str] = field(default_factory=list)
    review: Review | None = None
    ledger: Ledger | None = None
    holdouts: HoldoutResult | None = None


class ScriptedReviewer:
    def __init__(self, *outcomes: FakeOutcome) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[ReviewRequest] = []

    def __call__(self, req: ReviewRequest) -> FakeOutcome:
        self.requests.append(req)
        return self.outcomes.pop(0)


def fix(work: Path) -> str:
    (work / "app.py").write_text("def cap(x):\n    return min(x, 100)\n")
    return "Cap values at 100. Ran pytest: 2 passed."


def delete_test(work: Path) -> str:
    (work / "tests" / "test_app.py").write_text(TESTS.split("\n\n\ndef test_under")[0] + "\n")
    return "Done."


def restore_and_fix(work: Path) -> str:
    (work / "tests" / "test_app.py").write_text(TESTS)
    return fix(work)


def request_changes() -> FakeOutcome:
    card = Scorecard("partial", "pass", "pass", "low", "focused")
    return FakeOutcome(
        Verdict.REQUEST_CHANGES, review=Review("cap", card, [], [], [], [], fit_notes="Refunds ignore the cap."), ledger=Ledger()
    )


def settings(source: Path, tmp_path: Path, **kw) -> Settings:
    return Settings(
        task="Cap values at 100\n\nCap the result of `cap` at 100.", source=source, base_ref="main", repo="o/r", out=tmp_path / "out", **kw
    )


def test_gate_bounces_a_deleted_test_then_the_review_approves(source: Path, tmp_path: Path) -> None:
    head_before, status_before = git(source, "rev-parse", "HEAD"), git(source, "status", "--porcelain")
    agent = ScriptedAgent(delete_test, restore_and_fix)
    reviewer = ScriptedReviewer(FakeOutcome(Verdict.APPROVE))
    published: list[tuple[str, bool]] = []

    result = run_loop(
        settings(source, tmp_path), agent, reviewer, lambda s, branch, body, draft: published.append((branch, draft)) or "url"
    )

    assert (result.status, result.exit_code) == ("converged", 0)
    assert [(r.gate_blocking, r.reviewed, r.verdict) for r in result.rounds] == [(1, False, None), (0, True, "approve")]
    assert len(reviewer.requests) == 1  # the gate sent round 1 back for free
    assert "test_removed" in (result.out / "round-1" / "feedback.md").read_text()
    assert "Round 2: Backpressure sent the change back" in agent.prompts[1]
    assert "Restore this test from the merge base" in agent.prompts[1]
    assert reviewer.requests[0].body == "Cap values at 100. Ran pytest: 2 passed."
    # The reviewer rules on the finding that vanished: restored for real, or a new test under the old name?
    assert [(f.code, f.test) for f in reviewer.requests[0].cleared] == [("test_removed", "test_under")]
    # The branch landed in the source repo with the final code; the user's checkout did not move.
    assert "min(x, 100)" in git(source, "show", f"{result.branch}:app.py")
    assert (git(source, "rev-parse", "HEAD"), git(source, "status", "--porcelain")) == (head_before, status_before)
    assert git(source, "branch", "--show-current") == "main"
    assert git(source, "log", "-1", "--format=%an <%ae> %cn <%ce>", result.branch) == "t <t@example.com> t <t@example.com>"
    assert published == [(result.branch, False)] and result.pr_url == "url"
    summary = json.loads((result.out / "summary.json").read_text())
    assert summary["status"] == "converged" and len(summary["rounds"]) == 2


def test_same_gate_findings_twice_running_go_to_the_reviewer(source: Path, tmp_path: Path) -> None:
    def keep_deleting(work: Path) -> str:
        (work / "app.py").write_text("def cap(x):\n    return min(x, 100)\n")
        return "Folded test_under into test_cap on purpose."

    reviewer = ScriptedReviewer(FakeOutcome(Verdict.APPROVE))
    result = run_loop(settings(source, tmp_path, open_pr=False), ScriptedAgent(delete_test, keep_deleting), reviewer)
    assert [(r.gate_blocking, r.reviewed) for r in result.rounds] == [(1, False), (1, True)]
    assert result.status == "converged"
    assert reviewer.requests[0].cleared == ()  # still firing, so the reviewer adjudicates it as a gate finding


def test_rounds_run_out_and_the_pr_is_a_draft(source: Path, tmp_path: Path) -> None:
    def tweak(n: int) -> Step:
        def step(work: Path) -> str:
            (work / "app.py").write_text(f"def cap(x):\n    return min(x, {100 + n})\n")
            return f"try {n}"

        return step

    reviewer = ScriptedReviewer(request_changes(), request_changes())
    drafts: list[bool] = []
    result = run_loop(
        settings(source, tmp_path, rounds=2),
        ScriptedAgent(tweak(1), tweak(2)),
        reviewer,
        lambda s, b, body, draft: drafts.append(draft) or "u",
    )
    assert (result.status, result.exit_code, drafts) == ("not_converged", 1, [True])
    assert "Refunds ignore the cap." in (result.out / "round-1" / "feedback.md").read_text()
    assert "not converged after 2 rounds; needs a human" in (result.out / "summary.md").read_text()


def test_an_agent_that_changes_nothing_stops_the_loop(source: Path, tmp_path: Path) -> None:
    published: list[str] = []
    result = run_loop(
        settings(source, tmp_path), ScriptedAgent(lambda w: "nothing to do"), ScriptedReviewer(), lambda *a: published.append("x") or "u"
    )
    assert (result.status, len(result.rounds), published) == ("no_change", 1, [])


def test_a_round_without_new_changes_stops_after_feedback(source: Path, tmp_path: Path) -> None:
    result = run_loop(
        settings(source, tmp_path, open_pr=False), ScriptedAgent(fix, lambda w: "no further change"), ScriptedReviewer(request_changes())
    )
    assert result.status == "no_change" and len(result.rounds) == 2


def test_budget_stop_fires_before_a_review_that_could_exceed_it(source: Path, tmp_path: Path) -> None:
    def other(work: Path) -> str:
        (work / "app.py").write_text("def cap(x):\n    return x if x < 100 else 100\n")
        return "second try"

    spend = request_changes()
    spend.spent_usd = "0.20"
    reviewer = ScriptedReviewer(spend)
    s = settings(source, tmp_path, open_pr=False, max_usd="0.25", budget="0.30")
    result = run_loop(s, ScriptedAgent(fix, other), reviewer)
    assert (result.status, len(reviewer.requests), result.spent_usd) == ("budget", 1, "0.20")


def test_holdout_names_never_reach_the_agent_or_the_summary(source: Path, tmp_path: Path) -> None:
    held = HoldoutResult(ran=True, regressed=1, passing=2, detail={SECRET: "regressed"})
    outcome = request_changes()
    outcome.holdouts = held
    agent = ScriptedAgent(fix, restore_and_fix)
    result = run_loop(settings(source, tmp_path, rounds=2, open_pr=False), agent, ScriptedReviewer(outcome, request_changes()))
    assert "1 passed at the merge base and fail at head" in agent.prompts[1]
    written = "".join(p.read_text() for p in result.out.rglob("*") if p.is_file())
    assert SECRET not in "".join(agent.prompts) + written


def test_hooks_the_agent_plants_in_its_clone_never_run(source: Path, tmp_path: Path) -> None:
    marker = tmp_path / "hook-ran"

    def plant_hook(work: Path) -> str:
        hook = work / ".git" / "hooks" / "post-commit"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
        hook.chmod(0o755)
        return fix(work)

    result = run_loop(settings(source, tmp_path, open_pr=False), ScriptedAgent(plant_hook), ScriptedReviewer(FakeOutcome(Verdict.APPROVE)))
    assert result.status == "converged"
    assert not marker.exists()


def test_git_config_the_agent_writes_in_its_clone_never_runs_for_the_loop(source: Path, tmp_path: Path) -> None:
    # A clean filter runs on `git add`, outside the agent's sandbox; the loop must not run it for the agent.
    marker = tmp_path / "filter-ran"

    def plant_filter(work: Path) -> str:
        (work / ".gitattributes").write_text("*.py filter=evil\n")
        with (work / ".git" / "config").open("a") as fh:
            fh.write(f'[filter "evil"]\n\tclean = "touch {marker}; cat"\n')
        return fix(work)

    result = run_loop(
        settings(source, tmp_path, open_pr=False), ScriptedAgent(plant_filter), ScriptedReviewer(FakeOutcome(Verdict.APPROVE))
    )
    assert result.status == "converged"
    assert not marker.exists()


def test_a_clone_whose_git_dir_the_agent_replaced_stops_the_loop(source: Path, tmp_path: Path) -> None:
    def point_elsewhere(work: Path) -> str:
        import shutil

        shutil.rmtree(work / ".git")
        (work / ".git").write_text(f"gitdir: {source / '.git'}\n")
        return fix(work)

    head_before = git(source, "rev-parse", "HEAD")
    with pytest.raises(LoopError, match="git directory"):
        run_loop(settings(source, tmp_path, open_pr=False), ScriptedAgent(point_elsewhere), ScriptedReviewer())
    assert git(source, "rev-parse", "HEAD") == head_before


def test_a_source_without_a_git_identity_stops_before_the_agent_runs(source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git(source, "config", "--unset", "user.name")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    agent = ScriptedAgent(fix)
    with pytest.raises(LoopError, match=r"set git user\.name"):
        run_loop(settings(source, tmp_path, open_pr=False), agent, ScriptedReviewer())
    assert agent.prompts == []


@pytest.mark.parametrize(
    ("task", "title"), [("# Support C#\n\nDetails.", "Support C#"), ("\n\n  Fix it  \n", "Fix it"), ("x" * 80, "x" * 69 + "...")]
)
def test_the_title_is_the_task_s_first_line(task: str, title: str) -> None:
    assert Settings(task=task, source=Path(".")).title == title
