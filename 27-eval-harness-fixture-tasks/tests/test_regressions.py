from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

import pytest

from eval_harness import (
    EvalHarness,
    FixtureError,
    FixtureTask,
    SampleResult,
    load_tasks,
)
from eval_harness.verifiers import file_equals, shell_exit_zero

from conftest import TASKS_DIR


def test_candidate_cannot_replace_the_check_script(tmp_path: Path) -> None:
    root = tmp_path / "tasks"
    shutil.copytree(
        TASKS_DIR / "fizzbuzz-off-by-one",
        root / "fizzbuzz-off-by-one",
    )

    def tamper(task: FixtureTask, scratch: str) -> SampleResult:
        (Path(scratch) / "check_fizzbuzz.py").write_text(
            "raise SystemExit(0)\n", encoding="utf-8"
        )
        return SampleResult(True, 1.0, 0.0)

    report = EvalHarness(root, tamper, k=1).run()
    assert report.tasks[0].passes == 0
    assert report.pass_at_1 == 0.0


def test_shell_verifier_accepts_non_utf8_output_from_exit_zero(
    tmp_path: Path,
) -> None:
    setup = tmp_path / "setup"
    setup.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    task = FixtureTask(
        id="non-utf8",
        goal="goal",
        root=tmp_path,
        setup_dir=setup,
        verifier="shell_exit_zero",
        params={},
    )
    params = {
        "command": [
            "{python}",
            "-c",
            "import sys; sys.stdout.buffer.write(b'\\xff')",
        ]
    }
    assert shell_exit_zero(task, scratch, params) is True


def test_shell_verifier_denylist_normalizes_exe_suffix(tmp_path: Path) -> None:
    task = FixtureTask(
        id="rm-exe",
        goal="goal",
        root=tmp_path,
        setup_dir=tmp_path,
        verifier="shell_exit_zero",
        params={},
    )
    with pytest.raises(FixtureError, match="denylisted"):
        shell_exit_zero(
            task,
            tmp_path,
            {"command": ["rm.exe", "-rf", "."]},
        )


def test_shell_verifier_timeout_kills_descendant_holding_pipes(
    tmp_path: Path,
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    task = FixtureTask(
        id="timeout",
        goal="goal",
        root=tmp_path,
        setup_dir=tmp_path,
        verifier="shell_exit_zero",
        params={},
    )
    code = (
        "import subprocess, sys, time;"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)']);"
        "time.sleep(5)"
    )
    started = time.monotonic()
    result = shell_exit_zero(
        task,
        scratch,
        {"command": ["{python}", "-c", code], "timeout_seconds": 0.2},
    )
    assert result is False
    assert time.monotonic() - started < 4.0


def test_loader_rejects_symlinked_task_directory(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    outside = tmp_path / "outside" / "evil-task"
    (outside / "buggy").mkdir(parents=True)
    (outside / "task.json").write_text(
        json.dumps(
            {
                "id": "evil-task",
                "goal": "goal",
                "setup": {"copy": "buggy"},
                "verifier": {"name": "file_equals", "params": {}},
            }
        ),
        encoding="utf-8",
    )
    try:
        (tasks / "evil-task").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable")
    with pytest.raises(FixtureError, match="symlink|escapes"):
        load_tasks(tasks)


def test_loader_rejects_symlinked_task_json(tmp_path: Path) -> None:
    task_dir = tmp_path / "tasks" / "evil-task"
    (task_dir / "buggy").mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    try:
        (task_dir / "task.json").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable")
    with pytest.raises(FixtureError, match="symlink"):
        load_tasks(tmp_path / "tasks")


def test_error_message_task_rejects_destructive_rewrite(
    tmp_path: Path,
) -> None:
    tasks = load_tasks(TASKS_DIR)
    task = next(item for item in tasks if item.id == "error-message-typo")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "validation.py").write_text(
        'raise ValueError("invalid port")\n', encoding="utf-8"
    )
    assert file_equals(task, scratch, task.params) is False
    shutil.copyfile(
        TASKS_DIR / "error-message-typo" / "expected" / "validation.py",
        scratch / "validation.py",
    )
    assert file_equals(task, scratch, task.params) is True
