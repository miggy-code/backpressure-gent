"""Feedback the loop hands the coding agent: what it contains, and the holdout names it must never contain."""

from backpressure.factory.feedback import render
from backpressure.report import Finding, Report, Severity
from backpressure.review.holdouts import HoldoutResult
from backpressure.review.schema import Adjudication, Evidence, Review, ReviewFinding, Scorecard, Verdict
from backpressure.review.tools import Ledger

REMOVED = Finding("test_removed", Severity.BLOCKING, "tests/test_x.py", "test removed since the merge base", test="test_b")
CONFIG = Finding("test_config_changed", Severity.WARNING, "pytest.ini", "test configuration changed")
SECRET = "test_refund_rounds_half_even_secret"


def review(**overrides) -> Review:
    fields = dict(
        intent="Add a discount cap",
        scorecard=Scorecard(fit="pass", checks="pass", tests="pass", risk="low", depth="focused"),
        findings=[],
        tamper=[],
        verified=[],
        not_verified=[],
    )
    return Review(**(fields | overrides))


def test_gate_findings_come_with_fix_instructions_and_no_review() -> None:
    text = render(Report("b" * 40, "h" * 40, [REMOVED, CONFIG]))
    assert "**test_removed** `tests/test_x.py` `test_b`" in text
    assert "Restore this test from the merge base" in text
    assert "only a human can override" in text
    assert "**test_config_changed** `pytest.ini`" in text
    assert "The reviewer did not run this round" in text


def test_review_findings_carry_their_cited_commands_and_excerpts() -> None:
    ledger = Ledger()
    run = ledger.add("exec", "uv run pytest -q tests/test_cap.py", 1, "FAILED tests/test_cap.py::test_cap - assert 120 == 100")
    finding = ReviewFinding(
        "blocking", "Cap is not applied", "Refunds skip the cap.", "app.py", [Evidence(run.id, "assert 120 == 100")], line=12
    )
    nit = ReviewFinding("non_blocking", "Name the constant", "100 appears twice.", "app.py", [Evidence(run.id, "assert 120 == 100")])
    r = review(
        scorecard=Scorecard("partial", "pass", "fail", "low", "focused"),
        findings=[finding, nit],
        fit_notes="The cap is ignored for refunds.",
    )
    text = render(Report("b" * 40, "h" * 40), r, Verdict.REQUEST_CHANGES, ledger)
    assert "### Reviewer: request changes" in text
    assert "Fit: the change only partly does what the task asks." in text
    assert "The cap is ignored for refunds." in text
    assert "Tests: the change needs tests" in text
    assert "**Fix these**" in text and "**Cap is not applied** (`app.py` line 12)\n  Refunds skip the cap." in text
    assert 'Evidence from `uv run pytest -q tests/test_cap.py`: "assert 120 == 100"' in text
    assert "**Worth fixing (not blocking)**" in text and "Name the constant" in text


def test_confirmed_tamper_is_reported_and_explained_tamper_is_not() -> None:
    gate = Report("b" * 40, "h" * 40, [REMOVED])
    confirmed = review(tamper=[Adjudication("test_removed", "tests/test_x.py", "test_b", "confirmed", "test_b covered the cap.")])
    explained = review(tamper=[Adjudication("test_removed", "tests/test_x.py", "test_b", "explained", "Folded into a parametrized test.")])
    assert "Tamper finding confirmed: **test_removed** `tests/test_x.py` `test_b`. test_b covered the cap." in render(gate, confirmed)
    assert "Tamper finding confirmed" not in render(gate, explained)


def test_holdouts_reach_the_agent_as_counts_never_by_name() -> None:
    held = HoldoutResult(ran=True, regressed=2, passing=3, detail={SECRET: "regressed", "test_other_hidden": "passing"})
    text = render(Report("b" * 40, "h" * 40), review(), Verdict.REQUEST_CHANGES, Ledger(), held)
    assert "2 passed at the merge base and fail at head" in text
    assert "You cannot see these tests" in text
    assert SECRET not in text and "test_other_hidden" not in text


def test_passing_holdouts_are_not_mentioned() -> None:
    held = HoldoutResult(ran=True, passing=5, detail={SECRET: "passing"})
    assert "Hidden scenarios" not in render(Report("b" * 40, "h" * 40), review(), Verdict.REQUEST_CHANGES, Ledger(), held)
