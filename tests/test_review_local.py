"""Reviewing a local change (the feedback loop's rounds): the PR-shaped input and the holdout-names switch."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpressure.report import Finding, Report, Severity
from backpressure.review import pipeline
from backpressure.review import pr as prs
from backpressure.review.holdouts import HoldoutResult
from backpressure.review.loop import LoopResult, Status
from backpressure.review.model import Usage


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def change(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "work"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    (repo / "app.py").write_text("x = 1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "base")
    base = git(repo, "rev-parse", "HEAD")
    (repo / "app.py").write_text("x = 2\n")
    (repo / "new.py").write_text("y = 1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "change")
    return repo, base, git(repo, "rev-parse", "HEAD")


def test_a_local_change_is_shaped_like_a_pull_request(change: tuple[Path, str, str]) -> None:
    repo, base, head = change
    pull = prs.local("o/r", repo, base, head, "Bump x", "Changed x to 2.")
    assert (pull.number, pull.is_local, pull.base_sha, pull.head_sha, pull.files) == (0, True, base, head, ["app.py", "new.py"])
    assert "+x = 2" in pull.diff and "diff --git a/new.py b/new.py" in pull.diff
    kickoff = pipeline.build_kickoff(pull, base, Report(base, head), "Rules.")
    assert kickoff.startswith("Review a proposed change to o/r (not opened as a pull request yet).")
    assert "Changed x to 2." in kickoff


def test_the_kickoff_lists_gate_findings_earlier_rounds_cleared(change: tuple[Path, str, str]) -> None:
    repo, base, head = change
    pull = prs.local("o/r", repo, base, head, "Bump x", "Restored the test.")
    gone = Finding("test_removed", Severity.BLOCKING, "tests/test_app.py", "test removed", test="test_under", at_base=True)
    kickoff = pipeline.build_kickoff(pull, base, Report(base, head), "Rules.", cleared=[gone])
    section = kickoff.split("## Gate findings from earlier rounds")[1].split("\n## ")[0]
    assert '"test": "test_under"' in section and "It is a workaround if" in section
    assert "## Gate findings from earlier rounds" not in pipeline.build_kickoff(pull, base, Report(base, head), "Rules.")


def test_checkout_local_detaches_at_the_head(change: tuple[Path, str, str], tmp_path: Path) -> None:
    repo, _, head = change
    prs.checkout_local(repo, tmp_path / "copy", head)
    assert git(tmp_path / "copy", "rev-parse", "HEAD") == head


class FakeBox:
    setup_log = "setup ok"

    def __init__(self, checkout: Path) -> None:
        pass

    def __enter__(self) -> FakeBox:
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def env(self) -> list[str]:
        return ["PATH=/usr/bin"]


class FakeGateway:
    def __init__(self, *a: object, **kw: object) -> None:
        self.spend = {"spent_usd": "0.01"}

    def __enter__(self) -> SimpleNamespace:
        return SimpleNamespace(base_url="http://127.0.0.1:1", token="run-token")

    def __exit__(self, *exc: object) -> None:
        pass


@pytest.mark.parametrize(("names", "written"), [(True, True), (False, False)])
def test_holdout_names_are_written_only_when_asked(
    change: tuple[Path, str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, names: bool, written: bool
) -> None:
    repo, base, head = change
    holdouts = tmp_path / "holdouts" / "o" / "r"
    holdouts.mkdir(parents=True)
    (holdouts / "test_hidden.py").write_text("def test_hidden():\n    assert True\n")
    monkeypatch.setattr(pipeline, "load_api_key", lambda: "sk-test")
    monkeypatch.setattr(pipeline, "Sandbox", FakeBox)
    monkeypatch.setattr(pipeline, "Gateway", FakeGateway)
    monkeypatch.setattr(pipeline, "OpenAICompatibleClient", lambda *a: None)
    monkeypatch.setattr(pipeline, "run_holdouts", lambda *a: HoldoutResult(ran=True, passing=1, detail={"test_hidden": "passing"}))
    no_review = LoopResult(Status.MODEL_ERROR, None, [], 1, 1, Usage(0, 0, 0), ["model error"])
    monkeypatch.setattr(pipeline, "run_loop", lambda *a, **kw: no_review)

    out = tmp_path / "out"
    outcome = pipeline.review_local("o/r", repo, base, head, "t", "b", out, holdouts_root=tmp_path / "holdouts", holdout_names=names)
    assert outcome.verdict is None and outcome.spent_usd == "0.01"
    assert outcome.holdouts is not None and outcome.holdouts.passing == 1
    assert (out / "holdouts.json").exists() is written
