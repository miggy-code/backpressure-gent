"""Agent adapters against fake `codex` and `claude` executables on PATH."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from backpressure.factory.agents import CliAgent

# Records its argv, cwd, stdin and whether the reviewer key reached it, then acts like the real CLI's output.
FAKE = """#!/bin/sh
printf '%s\\n' "$@" > "$RECORD/argv"
pwd > "$RECORD/cwd"
cat > "$RECORD/stdin"
echo "${DEEPSEEK_API_KEY:-unset} ${GH_TOKEN:-unset}" > "$RECORD/env"
"""
CODEX = FAKE + """while [ $# -gt 0 ]; do [ "$1" = "-o" ] && printf 'Codex changed app.py.' > "$2"; shift; done\n"""
CLAUDE = FAKE + """printf '{"type":"result","result":"Claude changed app.py."}'\n"""


@pytest.fixture
def fake_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir, record = tmp_path / "bin", tmp_path / "record"
    bin_dir.mkdir()
    record.mkdir()
    for name, script in (("codex", CODEX), ("claude", CLAUDE), ("sleepy", "#!/bin/sh\nsleep 30 &\nwait\n")):
        (bin_dir / name).write_text(script)
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("RECORD", str(record))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-reviewer-key")
    monkeypatch.setenv("GH_TOKEN", "ghs-write-token")
    return record


def test_codex_runs_sandboxed_in_the_clone_with_the_prompt_on_stdin(fake_bin: Path, tmp_path: Path) -> None:
    work, logs = tmp_path / "work", tmp_path / "logs"
    work.mkdir()
    run = CliAgent("codex").run(work, "Cap values at 100.", logs, timeout=30)
    argv = (fake_bin / "argv").read_text().split()
    last = str(logs / "last-message.md")
    assert argv == ["exec", "--cd", str(work), "--sandbox", "workspace-write", "--ephemeral", "--color", "never", "-o", last, "-"]
    assert (fake_bin / "stdin").read_text() == "Cap values at 100."
    assert (run.message, run.exit_code, run.timed_out) == ("Codex changed app.py.", 0, False)
    assert (fake_bin / "env").read_text().split() == ["unset", "unset"]  # the agent never gets the key or a token
    assert (logs / "agent.log").exists()


def test_claude_runs_in_the_clone_and_its_message_is_the_json_result(fake_bin: Path, tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    run = CliAgent("claude").run(work, "Cap values at 100.", tmp_path / "logs", timeout=30)
    argv = (fake_bin / "argv").read_text().split()
    assert argv == ["-p", "--permission-mode", "auto", "--output-format", "json", "--no-session-persistence"]
    assert Path((fake_bin / "cwd").read_text().strip()).resolve() == work.resolve()
    assert run.message == "Claude changed app.py."
    assert (fake_bin / "env").read_text().split() == ["unset", "unset"]


def test_a_timeout_kills_the_agent_and_what_it_started(fake_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agent = CliAgent("codex")
    monkeypatch.setattr(agent, "argv", lambda workdir, log_dir: ["sleepy"])
    run = agent.run(tmp_path, "", tmp_path / "logs", timeout=1)
    assert run.timed_out and run.seconds < 10


def test_unknown_agents_are_refused() -> None:
    with pytest.raises(ValueError, match="use codex or claude"):
        CliAgent("gpt")


def test_a_non_json_claude_reply_is_kept_as_text(tmp_path: Path) -> None:
    assert CliAgent("claude").message("plain text\n", tmp_path) == "plain text"
    assert CliAgent("claude").message(json.dumps({"result": None}), tmp_path) == ""
