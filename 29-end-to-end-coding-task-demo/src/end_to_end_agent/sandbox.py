"""Minimal tool sandbox: argument schema, path jail, fixed test command."""

from __future__ import annotations

import math
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from .models import RunLimits, ToolCall
from .tooling import (
    PathViolation,
    tree_listing,
    validate_arguments,
    validate_read_path,
    validate_write_path,
)

DENIED_EXIT_CODE = -100
TIMEOUT_EXIT_CODE = -101
TRUNCATION_MARKER = "\n...[truncated]...\n"
_POST_KILL_DRAIN_SECONDS = 1.0


def _fit_utf8_bytes(text: str, byte_budget: int, *, from_end: bool) -> str:
    if byte_budget <= 0:
        return ""
    if len(text.encode("utf-8")) <= byte_budget:
        return text
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        candidate = (
            text[len(text) - middle :] if from_end else text[:middle]
        )
        if len(candidate.encode("utf-8")) <= byte_budget:
            low = middle
        else:
            high = middle - 1
    if from_end:
        return text[len(text) - low :] if low else ""
    return text[:low]


def _truncation_split(limit: int) -> tuple[int, int] | None:
    marker_bytes = len(TRUNCATION_MARKER.encode("utf-8"))
    if limit <= marker_bytes:
        return None
    body = limit - marker_bytes
    head_budget = (body + 1) // 2
    return head_budget, body - head_budget


def _cap_text(text: str, limit: int) -> str:
    if len(text.encode("utf-8")) <= limit:
        return text
    if limit <= 0:
        return ""
    split = _truncation_split(limit)
    if split is None:
        return _fit_utf8_bytes(text, limit, from_end=False)
    head_budget, tail_budget = split
    return (
        _fit_utf8_bytes(text, head_budget, from_end=False)
        + TRUNCATION_MARKER
        + _fit_utf8_bytes(text, tail_budget, from_end=True)
    )


class _BoundedCapture:
    """Keep only the first and last ``limit`` bytes of a stream."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._head = bytearray()
        self._tail = bytearray()
        self._total = 0

    def feed(self, chunk: bytes) -> None:
        remaining = self._limit - len(self._head)
        if remaining > 0:
            self._head.extend(chunk[:remaining])
        self._tail.extend(chunk)
        if len(self._tail) > self._limit:
            del self._tail[: len(self._tail) - self._limit]
        self._total += len(chunk)

    def value(self) -> bytes:
        if self._total <= self._limit:
            return bytes(self._head)
        return bytes(self._head) + bytes(self._tail)


def _drain_stream(stream: BinaryIO, capture: _BoundedCapture) -> None:
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                return
            capture.feed(chunk)
    except (OSError, ValueError):
        return


@dataclass(frozen=True, slots=True)
class SandboxResult:
    """The structured outcome of one sandboxed tool execution."""

    exit_code: int
    output: str
    denied: bool
    timed_out: bool
    reason: str | None
    duration_ms: float

    def __post_init__(self) -> None:
        if isinstance(self.exit_code, bool) or not isinstance(self.exit_code, int):
            raise ValueError("exit_code must be an integer")
        if not isinstance(self.output, str):
            raise ValueError("output must be a string")
        if not isinstance(self.denied, bool) or not isinstance(self.timed_out, bool):
            raise ValueError("denied and timed_out must be booleans")
        if self.reason is not None and (
            not isinstance(self.reason, str) or not self.reason
        ):
            raise ValueError("reason must be a non-empty string or None")
        if isinstance(self.duration_ms, bool) or not isinstance(
            self.duration_ms, (int, float)
        ):
            raise ValueError("duration_ms must be a number")
        duration = float(self.duration_ms)
        if not math.isfinite(duration) or duration < 0:
            raise ValueError("duration_ms must be finite and non-negative")
        object.__setattr__(self, "duration_ms", duration)
        if self.denied and self.timed_out:
            raise ValueError("a result cannot be denied and timed out")
        if (self.denied or self.timed_out) and not self.reason:
            raise ValueError("a refused result requires a reason")

    @property
    def ok(self) -> bool:
        return not self.denied and not self.timed_out and self.exit_code == 0

    def to_dict(self) -> dict[str, object]:
        return {
            "exit_code": self.exit_code,
            "output": self.output,
            "denied": self.denied,
            "timed_out": self.timed_out,
            "reason": self.reason,
            "duration_ms": self.duration_ms,
        }


class Sandbox:
    """Execute a fixed set of file and test tools inside one scratch root."""

    def __init__(self, root: str | Path, limits: RunLimits) -> None:
        if not isinstance(limits, RunLimits):
            raise TypeError("limits must be a RunLimits")
        root_path = Path(root).resolve()
        if not root_path.is_dir():
            raise ValueError(f"sandbox root must be an existing directory: {root}")
        self.root = root_path
        self.limits = limits

    def execute(self, call: ToolCall) -> SandboxResult:
        started = time.perf_counter()
        try:
            arguments = validate_arguments(call)
        except ValueError as exc:
            return self._denied_result(str(exc), started)

        if call.name == "read_file":
            return self._read(arguments["path"], started)
        if call.name == "write_file":
            return self._write(arguments["path"], arguments["content"], started)
        if call.name == "run_tests":
            return self._run_tests(started)
        return self._denied_result(f"unknown tool: {call.name!r}", started)

    def _read(self, relative: str, started: float) -> SandboxResult:
        try:
            path = validate_read_path(self.root, relative)
        except PathViolation as exc:
            return self._denied_result(str(exc), started)
        limit = self.limits.max_output_bytes
        try:
            if path.is_dir():
                listing = tree_listing(self.root)
                return self._success_result(_cap_text(listing, limit), started)
            size = path.stat().st_size
            if size <= limit:
                text = path.read_text(encoding="utf-8")
                return self._success_result(_cap_text(text, limit), started)
            split = _truncation_split(limit)
            if split is None:
                with path.open("rb") as handle:
                    head_text = handle.read(limit).decode(
                        "utf-8", errors="replace"
                    )
                return self._success_result(
                    _cap_text(head_text, limit), started
                )
            head_budget, tail_budget = split
            with path.open("rb") as handle:
                head_bytes = handle.read(head_budget)
                handle.seek(max(size - tail_budget, 0))
                tail_bytes = handle.read(tail_budget)
            combined = (
                head_bytes.decode("utf-8", errors="replace")
                + TRUNCATION_MARKER
                + tail_bytes.decode("utf-8", errors="replace")
            )
            return self._success_result(_cap_text(combined, limit), started)
        except (OSError, UnicodeError) as exc:
            return self._failed_result(f"read_file failed: {exc}", started)

    def _write(self, relative: str, content: str, started: float) -> SandboxResult:
        try:
            path = validate_write_path(self.root, relative)
        except PathViolation as exc:
            return self._denied_result(str(exc), started)
        try:
            data = content.encode("utf-8")
            descriptor, temporary = tempfile.mkstemp(
                dir=path.parent, prefix=".write-", suffix=".tmp"
            )
            temporary_path = Path(temporary)
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary_path, path)
            except BaseException:
                temporary_path.unlink(missing_ok=True)
                raise
        except (OSError, UnicodeError) as exc:
            return self._failed_result(f"write_file failed: {exc}", started)
        return self._success_result(
            f"wrote {len(data)} bytes to {relative}", started
        )

    @staticmethod
    def _test_command() -> list[str]:
        return [
            sys.executable,
            "-m",
            "unittest",
            "discover",
            "-s",
            "tests",
            "-v",
        ]

    def _test_environment(self) -> dict[str, str]:
        return {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self.root),
            "TMPDIR": str(self.root),
            "TEMP": str(self.root),
            "TMP": str(self.root),
            "PYTHONPATH": "",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
        }

    def _start_test_process(
        self, command: list[str], environment: dict[str, str]
    ) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            command,
            cwd=str(self.root),
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            start_new_session=(os.name == "posix"),
        )

    def _start_capture_threads(
        self,
        process: subprocess.Popen[bytes],
        stdout_capture: _BoundedCapture,
        stderr_capture: _BoundedCapture,
    ) -> list[threading.Thread]:
        stdout = process.stdout
        stderr = process.stderr
        assert stdout is not None and stderr is not None
        threads = [
            threading.Thread(
                target=_drain_stream,
                args=(stdout, stdout_capture),
                daemon=True,
            ),
            threading.Thread(
                target=_drain_stream,
                args=(stderr, stderr_capture),
                daemon=True,
            ),
        ]
        for thread in threads:
            thread.start()
        return threads

    def _wait_for_tests(
        self,
        process: subprocess.Popen[bytes],
        threads: list[threading.Thread],
    ) -> bool:
        timed_out = False
        try:
            process.wait(timeout=self.limits.test_timeout_seconds)
        except subprocess.TimeoutExpired:
            self._kill_process_group(process)
            timed_out = True
            try:
                process.wait(timeout=_POST_KILL_DRAIN_SECONDS)
            except subprocess.TimeoutExpired:
                pass
        for thread in threads:
            thread.join(timeout=_POST_KILL_DRAIN_SECONDS)
            if thread.is_alive():
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except (OSError, ValueError):
                            pass
        return timed_out

    def _run_tests(self, started: float) -> SandboxResult:
        try:
            process = self._start_test_process(
                self._test_command(), self._test_environment()
            )
        except OSError as exc:
            return self._failed_result(
                f"could not start tests: {exc}", started, code=127
            )

        stdout_capture = _BoundedCapture(self.limits.max_output_bytes)
        stderr_capture = _BoundedCapture(self.limits.max_output_bytes)
        threads = self._start_capture_threads(
            process, stdout_capture, stderr_capture
        )
        timed_out = self._wait_for_tests(process, threads)
        stdout = stdout_capture.value().decode("utf-8", errors="replace")
        stderr = stderr_capture.value().decode("utf-8", errors="replace")
        if timed_out:
            output = (
                f"timed out after {self.limits.test_timeout_seconds:g}s\n"
                f"--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}"
            )
            return SandboxResult(
                exit_code=TIMEOUT_EXIT_CODE,
                output=_cap_text(output, self.limits.max_output_bytes),
                denied=False,
                timed_out=True,
                reason=(
                    f"wall-clock timeout after "
                    f"{self.limits.test_timeout_seconds:g}s"
                ),
                duration_ms=self._elapsed_ms(started),
            )

        exit_code = process.returncode if process.returncode is not None else 1
        output = (
            f"exit_code={exit_code}\n"
            f"--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}"
        )
        return SandboxResult(
            exit_code=exit_code,
            output=_cap_text(output, self.limits.max_output_bytes),
            denied=False,
            timed_out=False,
            reason=None,
            duration_ms=self._elapsed_ms(started),
        )

    def _kill_process_group(self, process: subprocess.Popen[bytes]) -> None:
        if os.name == "posix":
            try:
                if os.getpgid(process.pid) == process.pid:
                    os.killpg(process.pid, signal.SIGKILL)
            except (AttributeError, OSError):
                pass
        try:
            process.kill()
        except OSError:
            pass


    def _success_result(self, output: str, started: float) -> SandboxResult:
        return SandboxResult(
            exit_code=0,
            output=output,
            denied=False,
            timed_out=False,
            reason=None,
            duration_ms=self._elapsed_ms(started),
        )

    def _denied_result(self, reason: str, started: float) -> SandboxResult:
        return SandboxResult(
            exit_code=DENIED_EXIT_CODE,
            output="",
            denied=True,
            timed_out=False,
            reason=reason,
            duration_ms=self._elapsed_ms(started),
        )

    def _failed_result(
        self, reason: str, started: float, *, code: int = 1
    ) -> SandboxResult:
        return SandboxResult(
            exit_code=code,
            output=reason,
            denied=False,
            timed_out=False,
            reason=None,
            duration_ms=self._elapsed_ms(started),
        )

    def _elapsed_ms(self, started: float) -> float:
        return round((time.perf_counter() - started) * 1000.0, 3)


__all__ = [
    "DENIED_EXIT_CODE",
    "TIMEOUT_EXIT_CODE",
    "Sandbox",
    "SandboxResult",
]
