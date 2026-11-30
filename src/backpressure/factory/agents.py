"""Coding agents the feedback loop drives: one non-interactive run per round, prompt on stdin."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

# Never handed to the agent: the reviewer's key and GitHub tokens (the loop pushes and opens PRs, not the agent).
WITHHELD_ENV = ("DEEPSEEK_API_KEY", "GH_TOKEN", "GITHUB_TOKEN", "AGENTGATE_OPENAI_COMPATIBLE_API_KEY")


@dataclass(frozen=True)
class AgentRun:
    message: str  # the agent's final message: the change's description
    exit_code: int
    seconds: float
    timed_out: bool = False


class Agent(Protocol):
    name: str

    def run(self, workdir: Path, prompt: str, log_dir: Path, timeout: int) -> AgentRun: ...


class CliAgent:
    """An agent CLI run in `workdir` with the prompt on stdin; stdout and stderr go to `agent.log`."""

    def __init__(self, name: str) -> None:
        if name not in ("codex", "claude"):
            raise ValueError(f"unknown agent {name!r}: use codex or claude")
        self.name = name

    def argv(self, workdir: Path, log_dir: Path) -> list[str]:
        if self.name == "codex":
            # workspace-write: commands may write only inside the clone, and have no network.
            last = str(log_dir / "last-message.md")
            return [
                "codex",
                "exec",
                "--cd",
                str(workdir),
                "--sandbox",
                "workspace-write",
                "--ephemeral",
                "--color",
                "never",
                "-o",
                last,
                "-",
            ]
        return ["claude", "-p", "--permission-mode", "auto", "--output-format", "json", "--no-session-persistence"]

    def message(self, stdout: str, log_dir: Path) -> str:
        if self.name == "codex":
            last = log_dir / "last-message.md"
            return last.read_text().strip() if last.exists() else ""
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError:
            return stdout.strip()
        return str(data.get("result") or "").strip() if isinstance(data, dict) else ""

    def run(self, workdir: Path, prompt: str, log_dir: Path, timeout: int) -> AgentRun:
        log_dir.mkdir(parents=True, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if k not in WITHHELD_ENV}
        start = time.monotonic()
        # Own process group, so a timeout also stops the shells and test runs the agent started.
        proc = subprocess.Popen(
            self.argv(workdir, log_dir), cwd=workdir, env=env, text=True, start_new_session=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )  # fmt: skip
        timed_out = False
        try:
            stdout, stderr = proc.communicate(prompt, timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            with contextlib.suppress(ProcessLookupError):  # it may exit just as the timeout fires
                os.killpg(proc.pid, signal.SIGKILL)
            stdout, stderr = proc.communicate()
        (log_dir / "agent.log").write_text(f"$ {' '.join(self.argv(workdir, log_dir))}\n\n{stdout}\n--- stderr ---\n{stderr}")
        return AgentRun(self.message(stdout, log_dir), proc.returncode, round(time.monotonic() - start, 1), timed_out)
