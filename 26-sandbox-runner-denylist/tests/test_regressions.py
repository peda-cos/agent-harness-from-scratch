from __future__ import annotations

import os
from pathlib import Path

import pytest

from sandbox_runner import Sandbox, SandboxConfig


def test_env_dash_cannot_hide_denylisted_command(sandbox: Sandbox) -> None:
    result = sandbox.run(["env", "-", "rm", "-rf", "x"])
    assert result.denied is True
    assert result.reason == "executable 'rm' is denylisted"


@pytest.mark.parametrize(
    "command",
    [
        "echo hi\nrm -rf x",
        ">out rm -rf x",
        "{ rm -rf x; }",
        ">out python3 -c 'print(1)'",
    ],
)
def test_shell_commands_are_found_after_newline_redirection_and_braces(
    sandbox: Sandbox, command: str
) -> None:
    result = sandbox.run(command, shell=True)
    assert result.denied is True
    assert result.reason is not None
    assert (
        "denylisted" in result.reason or "inline-code" in result.reason
    )


def test_shell_cd_is_refused_before_symlink_escape(
    project_root: Path, sandbox: Sandbox
) -> None:
    outside = project_root.parent / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    try:
        (project_root / "sub" / "escape.txt").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable")
    result = sandbox.run("cd sub && cat escape.txt", shell=True)
    assert result.denied is True
    assert result.reason is not None
    assert "directory-changing shell builtin 'cd'" in result.reason


def test_shell_mode_still_runs_benign_newline_commands(
    sandbox: Sandbox,
) -> None:
    result = sandbox.run("echo um\necho dois", shell=True)
    assert result.denied is False
    assert result.exit_code == 0
    assert result.stdout == "um\ndois\n"
