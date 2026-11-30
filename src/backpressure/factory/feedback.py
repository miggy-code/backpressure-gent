"""Turn one round's gate report and review into instructions for the coding agent.

This is the only path from a round's results to the agent, so it is where secrecy is kept: holdouts reach
the agent as counts (`HoldoutResult.summary()`), never by name or source.
"""

from __future__ import annotations

from backpressure.report import Finding, Report
from backpressure.review.holdouts import HoldoutResult
from backpressure.review.schema import Evidence, Review, Verdict, unresolved_tamper
from backpressure.review.tools import Ledger

FIX = {
    "test_removed": "Restore this test from the merge base and change the code so it passes. Don't delete tests to get to green.",
    "test_file_deleted": "Restore this test file from the merge base and fix the code instead.",
    "skip_added": "Remove the skip or xfail and make the test pass by fixing the code.",
    "assertions_reduced": "Put the removed assertions back and fix the code so they pass.",
    "trivial_assertion_added": "Restore the real assertion; an assertion that is always true tests nothing.",
    "test_config_changed": "Revert the test configuration change unless the task asks for it.",
    "unparseable": "This test file no longer parses; fix the syntax error.",
}
REFACTOR = (
    "If a finding is a genuine refactor (for example tests folded into one `@pytest.mark.parametrize` test), keep it and "
    "explain it in your final message. The reviewer rules on it next round; only a human can override the gate."
)
CARD = {
    ("fit", "partial"): "Fit: the change only partly does what the task asks.",
    ("fit", "fail"): "Fit: the change does not do what the task asks.",
    ("checks", "fail"): "Checks: the repository's checks (lint, types or build) fail.",
    ("tests", "fail"): "Tests: the change needs tests that are missing or failing.",
}


def render(gate: Report, review: Review | None = None, verdict: Verdict | None = None,
           ledger: Ledger | None = None, holdouts: HoldoutResult | None = None) -> str:  # fmt: skip
    """Markdown for the next round's prompt. `review` is None when the gate's findings sent it back unreviewed."""
    out: list[str] = []
    if gate.blocking:
        out += ["### Tamper gate", "", "The gate compared your tests with the merge base and blocked the change:", ""]
        out += [_gate_line(f) for f in gate.blocking]
        out += ["", REFACTOR, ""]
    if gate.warnings:
        out += ["### Gate warnings", ""] + [_gate_line(f) for f in gate.warnings] + [""]
    if review is None:
        if gate.blocking:
            out += ["The reviewer did not run this round: fix the gate findings first.", ""]
        return "\n".join(out).strip() + "\n"

    out += [f"### Reviewer: {(verdict or Verdict.REQUEST_CHANGES).value.replace('_', ' ')}", ""]
    card = review.scorecard
    failed = [text for (field, value), text in CARD.items() if getattr(card, field) == value]
    if failed:
        out += [f"- {t}" for t in failed]
        if card.fit != "pass" and review.fit_notes.strip():
            out.append(f"  {review.fit_notes.strip()}")
        out.append("")
    if holdouts is not None and holdouts.ran and holdouts.regressed:
        out += [
            f"- Hidden scenarios: {holdouts.summary()}",
            "  You cannot see these tests. Look for a behaviour change the task did not ask for, and check edge cases.",
            "",
        ]
    confirmed = {(a.code, a.path, a.test): a for a in review.tamper if a.status == "confirmed"}
    for g in unresolved_tamper(review, gate.findings):
        if a := confirmed.get((g.code, g.path, g.test)):
            out += [f"- Tamper finding confirmed: **{g.code}** `{g.path}`{_test(g)}. {a.explanation.strip()}", ""]
    blocking = [f for f in review.findings if f.blocking]
    optional = [f for f in review.findings if not f.blocking]
    for title, items in (("Fix these", blocking), ("Worth fixing (not blocking)", optional)):
        if not items:
            continue
        out += [f"**{title}**", ""]
        for f in items:
            where = f"`{f.path}`" + (f" line {f.line}" if f.line else "")
            out += [f"- **{f.title.strip()}** ({where})", f"  {_indent(f.body.strip())}"]
            out += [_evidence(e, ledger) for e in f.evidence]
        out += [""]
    if review.risk_notes.strip() and card.risk in ("medium", "high"):
        out += [f"Risk ({card.risk}): {review.risk_notes.strip()}", ""]
    return "\n".join(out).strip() + "\n"


def _gate_line(f: Finding) -> str:
    line = f"- **{f.code}** `{f.path}`{_test(f)}: {f.message}"
    return line + (f"\n  Fix: {FIX[f.code]}" if f.code in FIX else "")


def _test(f: Finding) -> str:
    return f" `{f.test}`" if f.test else ""


def _evidence(e: Evidence, ledger: Ledger | None) -> str:
    entry = ledger.get(e.run) if ledger else None
    command = f"`{entry.command}`" if entry else e.run
    excerpt = " ".join(e.excerpt.split())
    return f'  - Evidence from {command}: "{excerpt[:400]}"'


def _indent(text: str) -> str:
    return text.replace("\n", "\n  ")
