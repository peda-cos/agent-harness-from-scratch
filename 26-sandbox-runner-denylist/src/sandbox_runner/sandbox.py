"""A development-time subprocess guardrail with a denylist and a path jail."""

from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import BinaryIO, cast

from .models import (
    DENIED_EXIT_CODE,
    TIMEOUT_EXIT_CODE,
    TRUNCATION_MARKER,
    SandboxConfig,
    SandboxResult,
)

SHELL_METACHARS = (";", "|", "&", ">", "<", "`", "$(", "\n", "\r")
_SHELL_METACHAR_RE = re.compile(
    "|".join(re.escape(meta) for meta in SHELL_METACHARS)
)
INLINE_CODE_FLAGS = frozenset({"-", "--eval", "--exec", "--print", "--run"})
INLINE_CODE_PREFIXES = ("-c", "-e", "-m", "-p", "-r")
SHELL_SEPARATORS = frozenset(
    {";", "&&", "||", "|", "&", "(", ")", "{", "}", "\n"}
)
SHELL_REDIRECTION_TOKENS = frozenset(
    {">", ">>", "<", "<<", "<<<", "<>", ">&", "<&", ">|", "&>", "&>>", "<<-"}
)
SHELL_DIRECTORY_BUILTINS = frozenset({"cd", "pushd", "popd"})
SHELL_PREFIX_KEYWORDS = frozenset(
    {
        "!",
        "case",
        "do",
        "done",
        "elif",
        "else",
        "esac",
        "fi",
        "for",
        "function",
        "if",
        "in",
        "then",
        "time",
        "until",
        "while",
    }
)
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_WRAPPERS = frozenset(
    {"command", "env", "exec", "nice", "nohup", "setsid", "stdbuf", "timeout"}
)
_ENV_VALUE_OPTIONS = frozenset({"-u", "--unset", "-C", "--chdir"})
_NICE_VALUE_OPTIONS = frozenset({"-n", "--adjustment"})
_TIMEOUT_VALUE_OPTIONS = frozenset(
    {"-s", "--signal", "-k", "--kill-after"}
)
_STDBUF_VALUE_OPTIONS = frozenset(
    {"-i", "-o", "-e", "--input", "--output", "--error"}
)
_EXEC_VALUE_OPTIONS = frozenset({"-a"})
_ENV_ALLOWLIST = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LANGUAGE",
    "TZ",
    "TERM",
    "COLUMNS",
    "LINES",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
)
_POST_KILL_DRAIN_SECONDS = 1.0
_READ_CHUNK_BYTES = 64 * 1024


class _BoundedOutput:
    """Retain only the bytes truncate_bytes would keep for one stream."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        marker_bytes = len(TRUNCATION_MARKER)
        self._truncated_at_limit = limit <= marker_bytes
        if self._truncated_at_limit:
            self._head_limit = limit
            self._head_bytes = limit
            self._tail_limit = 0
        else:
            body = limit - marker_bytes
            head = (body + 1) // 2
            self._head_limit = limit
            self._head_bytes = head
            self._tail_limit = body - head
        self._head = bytearray()
        self._tail = bytearray()
        self._total = 0

    def feed(self, chunk: bytes) -> None:
        remaining = self._head_limit - len(self._head)
        if remaining > 0:
            self._head.extend(chunk[:remaining])
        if self._tail_limit:
            self._tail.extend(chunk)
            if len(self._tail) > self._tail_limit:
                del self._tail[: len(self._tail) - self._tail_limit]
        self._total += len(chunk)

    def finish(self) -> tuple[bytes, bool]:
        if self._total <= self._limit:
            return bytes(self._head), False
        if self._truncated_at_limit:
            return bytes(self._head[: self._limit]), True
        tail = (
            bytes(self._tail[-self._tail_limit :])
            if self._tail_limit
            else b""
        )
        return (
            bytes(self._head[: self._head_bytes]) + TRUNCATION_MARKER + tail,
            True,
        )


def _drain_stream(stream: BinaryIO, capture: _BoundedOutput) -> None:
    try:
        while True:
            chunk = stream.read(_READ_CHUNK_BYTES)
            if not chunk:
                return
            capture.feed(chunk)
    except (OSError, ValueError):
        return


@dataclass(frozen=True, slots=True)
class _Invocation:
    """The normalized and inspected shape of one call."""

    tokens: tuple[str, ...]
    command_positions: tuple[int, ...]
    path_args: tuple[str, ...]
    command: tuple[str, ...] | str
    shell: bool


def _is_runtime_bool(value: object) -> bool:
    return isinstance(value, bool)


def _coerce_path_text(value: object) -> tuple[str | None, str | None]:
    try:
        raw = os.fspath(
            cast(str | bytes | os.PathLike[str] | os.PathLike[bytes], value)
        )
    except TypeError:
        return None, "cwd must be a string or path-like object"
    if not isinstance(raw, str):
        return None, "cwd must be a string or path-like object"
    return raw, None


def _command_name(value: str) -> str:
    name = os.path.basename(value).lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name


def _is_interpreter(name: str, block: frozenset[str]) -> bool:
    if name in block:
        return True
    for entry in block:
        if not name.startswith(entry):
            continue
        suffix = name[len(entry) :]
        parts = [part for part in suffix.strip(".").split(".") if part]
        if parts and all(part.isdigit() for part in parts):
            return True
    return False


def _is_inline_flag(token: str) -> bool:
    return token in INLINE_CODE_FLAGS or token.startswith(INLINE_CODE_PREFIXES)


def _string_sequence(argv: object) -> tuple[list[str] | None, str | None]:
    if isinstance(argv, (bytes, bytearray)) or not isinstance(argv, Sequence):
        return None, "argv must be a sequence of strings"
    if len(argv) == 0:
        return None, "argv cannot be empty"
    tokens: list[str] = []
    for entry in argv:
        if not isinstance(entry, str):
            return None, "argv entries must be strings"
        if "\x00" in entry:
            return None, "argument contains a NUL byte"
        tokens.append(entry)
    return tokens, None


def _prepare_shell_command(command: str) -> str:
    """Normalize shell newlines while preserving quoted content."""

    prepared: list[str] = []
    quote: str | None = None
    index = 0
    length = len(command)
    while index < length:
        character = command[index]
        if quote == "'":
            prepared.append(character)
            if character == "'":
                quote = None
            index += 1
            continue
        if quote == '"':
            if character == "\\" and index + 1 < length:
                following = command[index + 1]
                if following == "\n":
                    index += 2
                    continue
                if following == "\r":
                    index += (
                        3
                        if index + 2 < length and command[index + 2] == "\n"
                        else 2
                    )
                    continue
                prepared.append(character)
                prepared.append(following)
                index += 2
                continue
            prepared.append(character)
            if character == '"':
                quote = None
            index += 1
            continue
        if character in {"'", '"'}:
            quote = character
            prepared.append(character)
            index += 1
            continue
        if character == "\\":
            if index + 1 < length and command[index + 1] in {"\r", "\n"}:
                if command[index + 1] == "\r" and (
                    index + 2 < length and command[index + 2] == "\n"
                ):
                    index += 3
                else:
                    index += 2
                continue
            if index + 1 < length:
                prepared.append(character)
                prepared.append(command[index + 1])
                index += 2
                continue
            prepared.append(character)
            index += 1
            continue
        if character in {"\r", "\n"}:
            if character == "\r" and (
                index + 1 < length and command[index + 1] == "\n"
            ):
                index += 2
            else:
                index += 1
            prepared.append(";")
            continue
        prepared.append(character)
        index += 1
    return "".join(prepared)


def _shell_tokens(command: str) -> list[str]:
    lexer = shlex.shlex(
        _prepare_shell_command(command),
        posix=True,
        punctuation_chars=True,
    )
    lexer.whitespace_split = True
    return list(lexer)


def _command_positions(tokens: Sequence[str]) -> tuple[int, ...]:
    positions: list[int] = []
    index = 0
    length = len(tokens)
    at_command_start = True
    while index < length:
        token = tokens[index]
        if token in SHELL_SEPARATORS:
            at_command_start = True
            index += 1
            continue
        if not at_command_start:
            index += 1
            continue
        if (
            _ASSIGNMENT.match(token)
            or token in SHELL_PREFIX_KEYWORDS
            or token in {"{", "}"}
        ):
            index += 1
            continue
        if (
            token.isdigit()
            and index + 1 < length
            and tokens[index + 1] in SHELL_REDIRECTION_TOKENS
        ):
            index += 1
            continue
        if token in SHELL_REDIRECTION_TOKENS:
            index += 2
            continue
        positions.append(index)
        at_command_start = False
        index += 1
    return tuple(positions)


def _skip_options(
    tokens: Sequence[str], cursor: int, value_options: frozenset[str]
) -> int:
    """Advance past wrapper options, consuming values only when required."""

    while cursor < len(tokens):
        token = tokens[cursor]
        if token == "--":
            return cursor + 1
        if not token.startswith("-") or token == "-":
            return cursor
        cursor += 1
        if "=" not in token and token in value_options:
            cursor += 1
    return cursor


def _wrapper_target(
    tokens: Sequence[str], index: int
) -> tuple[int | None, str | None]:
    """Return the command a known wrapper executes, or a refusal reason."""

    name = _command_name(tokens[index])
    if name not in _WRAPPERS:
        return None, None
    cursor = index + 1

    if name == "env":
        while cursor < len(tokens):
            token = tokens[cursor]
            if token == "--":
                cursor += 1
                break
            if token == "-":
                cursor += 1
                continue
            if token.startswith("-") and token != "-":
                combined = not token.startswith("--") and "S" in token[1:]
                if token == "-S" or token.startswith("--split-string") or combined:
                    return (
                        None,
                        f"wrapper 'env' option {token!r} cannot be inspected",
                    )
                option, separator, _ = token.partition("=")
                cursor += 1
                if not separator and option in _ENV_VALUE_OPTIONS:
                    cursor += 1
                continue
            if _ASSIGNMENT.match(token):
                cursor += 1
                continue
            break
        return (cursor if cursor < len(tokens) else None), None

    if name == "command":
        while cursor < len(tokens):
            token = tokens[cursor]
            if token in {"-v", "-V"}:
                return None, None
            if not token.startswith("-") or token == "-":
                break
            cursor += 1
        return (cursor if cursor < len(tokens) else None), None

    if name == "timeout":
        cursor = _skip_options(tokens, cursor, _TIMEOUT_VALUE_OPTIONS)
        cursor += 1
        return (cursor if cursor < len(tokens) else None), None

    value_options = {
        "nice": _NICE_VALUE_OPTIONS,
        "stdbuf": _STDBUF_VALUE_OPTIONS,
        "exec": _EXEC_VALUE_OPTIONS,
    }.get(name, frozenset())
    cursor = _skip_options(tokens, cursor, value_options)
    return (cursor if cursor < len(tokens) else None), None


def _expanded_command_positions(
    tokens: Sequence[str], positions: Sequence[int]
) -> tuple[tuple[int, ...], str | None]:
    """Unwrap commands that execute another command, preserving order."""

    expanded: list[int] = []
    pending = list(positions)
    seen: set[int] = set()
    while pending:
        position = pending.pop(0)
        if position in seen or position >= len(tokens):
            continue
        seen.add(position)
        expanded.append(position)
        target, reason = _wrapper_target(tokens, position)
        if reason is not None:
            return tuple(expanded), reason
        if target is not None:
            pending.append(target)
    return tuple(expanded), None


class Sandbox:
    """Run one call after four pure refusal axes have passed."""

    def __init__(self, config: SandboxConfig) -> None:
        if not isinstance(config, SandboxConfig):
            raise TypeError("config must be a SandboxConfig")
        self.config = config
        self._root = str(config.project_root)
        self._root_key = os.path.normcase(self._root)

    def run(
        self,
        argv: Sequence[str] | str,
        *,
        shell: bool = False,
        cwd: str | os.PathLike[str] | None = None,
    ) -> SandboxResult:
        started = time.perf_counter()
        if not _is_runtime_bool(shell):
            return self._denied_result("shell must be a boolean", started)

        invocation, reason = self._normalize(argv, shell)
        if invocation is None:
            return self._denied_result(reason or "invalid invocation", started)

        positions, wrapper_reason = _expanded_command_positions(
            invocation.tokens, invocation.command_positions
        )
        if wrapper_reason is not None:
            reason = (
                f"{wrapper_reason} in shell command"
                if invocation.shell
                else wrapper_reason
            )
            return self._denied_result(reason, started)

        reason = self._denylist_violation(
            invocation.tokens,
            positions,
            shell=invocation.shell,
        )
        if reason is not None:
            return self._denied_result(reason, started)

        reason = self._interpreter_violation(
            invocation.tokens,
            positions,
            shell=invocation.shell,
        )
        if reason is not None:
            return self._denied_result(reason, started)

        if invocation.shell:
            reason = self._directory_builtin_violation(
                invocation.tokens,
                positions,
            )
            if reason is not None:
                return self._denied_result(reason, started)

        if not invocation.shell:
            reason = self._metachar_violation(invocation.tokens)
            if reason is not None:
                return self._denied_result(reason, started)

        resolved_paths: dict[
            tuple[str, str, str], tuple[str | None, str | None]
        ] = {}
        lexists_cache: dict[tuple[str, str], bool] = {}
        resolved_cwd, reason = self._resolve_working_directory(
            cwd, resolved_paths
        )
        if resolved_cwd is None:
            return self._denied_result(reason or "invalid cwd", started)

        reason = self._path_jail_violation(
            invocation.path_args,
            resolved_cwd,
            resolved_paths,
            lexists_cache,
        )
        if reason is not None:
            return self._denied_result(reason, started)

        return self._spawn_process(invocation, resolved_cwd, started)

    def _normalize(
        self, argv: object, shell: bool
    ) -> tuple[_Invocation | None, str | None]:
        if shell:
            return self._normalize_shell(argv)
        return self._normalize_exec(argv)

    def _normalize_exec(
        self, argv: object
    ) -> tuple[_Invocation | None, str | None]:
        if isinstance(argv, str):
            return None, "argv must be a sequence of strings"
        tokens, reason = _string_sequence(argv)
        if tokens is None:
            return None, reason
        if not tokens[0]:
            return None, "executable name cannot be empty"
        return (
            _Invocation(
                tokens=tuple(tokens),
                command_positions=(0,),
                path_args=tuple(tokens[1:]),
                command=tuple(tokens),
                shell=False,
            ),
            None,
        )

    def _normalize_shell(
        self, argv: object
    ) -> tuple[_Invocation | None, str | None]:
        if isinstance(argv, str):
            if not argv:
                return None, "shell command is empty"
            if "\x00" in argv:
                return None, "argument contains a NUL byte"
            command = argv
        else:
            entries, reason = _string_sequence(argv)
            if entries is None:
                return None, reason
            if len(entries) == 1:
                command = entries[0]
                if not command:
                    return None, "shell command is empty"
            else:
                command = shlex.join(entries)

        try:
            tokens = _shell_tokens(command)
        except ValueError as exc:
            return None, f"shell command is not parseable: {exc}"
        if not tokens:
            return None, "shell command is empty"

        positions = _command_positions(tokens)
        position_set = set(positions)
        path_args = tuple(
            token
            for index, token in enumerate(tokens)
            if index not in position_set
        )
        return (
            _Invocation(
                tokens=tuple(tokens),
                command_positions=positions,
                path_args=path_args,
                command=command,
                shell=True,
            ),
            None,
        )

    def _denylist_violation(
        self,
        tokens: Sequence[str],
        positions: Sequence[int],
        *,
        shell: bool,
    ) -> str | None:
        for position in positions:
            if position >= len(tokens):
                continue
            name = _command_name(tokens[position])
            if name in self.config.denylist:
                reason = f"executable '{name}' is denylisted"
                if shell:
                    reason += " in shell command"
                return reason
        return None

    def _interpreter_violation(
        self,
        tokens: Sequence[str],
        positions: Sequence[int],
        *,
        shell: bool,
    ) -> str | None:
        for position in positions:
            if position >= len(tokens):
                continue
            name = _command_name(tokens[position])
            if not _is_interpreter(name, self.config.interpreter_block):
                continue
            index = position + 1
            while index < len(tokens):
                token = tokens[index]
                if shell and token in SHELL_SEPARATORS:
                    break
                if _is_inline_flag(token):
                    return (
                        f"interpreter '{name}' with inline-code flag "
                        f"'{token}' is denied"
                    )
                index += 1
        return None

    def _metachar_violation(self, tokens: Sequence[str]) -> str | None:
        for token in tokens:
            if _SHELL_METACHAR_RE.search(token) is not None:
                return f"shell metacharacter in argument: {token!r}"
        return None

    def _directory_builtin_violation(
        self, tokens: Sequence[str], positions: Sequence[int]
    ) -> str | None:
        for position in positions:
            if position >= len(tokens):
                continue
            name = _command_name(tokens[position])
            if name in SHELL_DIRECTORY_BUILTINS:
                return (
                    f"directory-changing shell builtin '{name}' "
                    "cannot be path-checked"
                )
        return None

    def _resolve_working_directory(
        self,
        cwd: str | os.PathLike[str] | None,
        resolved_paths: dict[
            tuple[str, str, str], tuple[str | None, str | None]
        ],
    ) -> tuple[str | None, str | None]:
        if cwd is None:
            return self._root, None
        raw, reason = _coerce_path_text(cwd)
        if raw is None:
            return None, reason
        if not raw:
            return None, "cwd cannot be empty"
        resolved, reason = self._resolve_jailed_path(
            raw,
            self._root,
            label="cwd",
            resolved_paths=resolved_paths,
        )
        if resolved is None:
            return None, reason
        if not os.path.isdir(resolved):
            return None, f"cwd {raw!r} is not an existing directory"
        return resolved, None

    def _resolve_jailed_path(
        self,
        value: str,
        base: str,
        *,
        label: str,
        resolved_paths: dict[
            tuple[str, str, str], tuple[str | None, str | None]
        ],
    ) -> tuple[str | None, str | None]:
        memo_key = (label, base, value)
        cached = resolved_paths.get(memo_key)
        if cached is not None:
            return cached
        expanded = self._expand_home_inside_root(value)
        if expanded is None:
            result: tuple[str | None, str | None] = (
                None,
                f"home-relative path {value!r} is not allowed",
            )
        else:
            candidate = expanded
            if not os.path.isabs(candidate):
                candidate = os.path.join(base, candidate)
            resolved = os.path.realpath(candidate)
            if not self._is_within_root(resolved):
                result = (
                    None,
                    f"{label} {value!r} escapes project root: {resolved}",
                )
            else:
                result = (resolved, None)
        resolved_paths[memo_key] = result
        return result

    def _path_jail_violation(
        self,
        path_args: Sequence[str],
        cwd: str,
        resolved_paths: dict[
            tuple[str, str, str], tuple[str | None, str | None]
        ],
        lexists_cache: dict[tuple[str, str], bool],
    ) -> str | None:
        for arg in path_args:
            for value in self._path_candidates(arg):
                if not self._is_path_argument(value, cwd, lexists_cache):
                    continue
                _resolved, reason = self._resolve_jailed_path(
                    value,
                    cwd,
                    label="path",
                    resolved_paths=resolved_paths,
                )
                if reason is not None:
                    return reason
        return None

    def _path_candidates(self, arg: str) -> tuple[str, ...]:
        values = [arg]
        if "=" in arg:
            values.append(arg.split("=", 1)[1])
        if arg.startswith("-"):
            if "/" in arg:
                index = arg.find("/")
                prefix = arg[:index]
                # Attached ../ and ./ paths are handled by the relative
                # candidate below; treating their slash as absolute is wrong.
                if index > 0 and not prefix.endswith((".", "..")):
                    values.append(arg[index:])
            if ".." in arg:
                index = arg.find("..")
                if index > 0:
                    values.append(arg[index:])
        return tuple(dict.fromkeys(values))

    def _is_path_argument(
        self,
        value: str,
        cwd: str,
        lexists_cache: dict[tuple[str, str], bool],
    ) -> bool:
        if not value:
            return False
        if value.startswith("~"):
            return True
        if value in (".", ".."):
            return True
        if value.startswith(("./", "../", ".\\", "..\\")):
            return True
        if os.path.isabs(value):
            return True
        if "/" in value:
            return True
        if os.sep != "/" and os.sep in value:
            return True
        if os.altsep is not None and os.altsep in value:
            return True
        memo_key = (cwd, value)
        if memo_key in lexists_cache:
            return lexists_cache[memo_key]
        exists = os.path.lexists(os.path.join(cwd, value))
        lexists_cache[memo_key] = exists
        return exists

    def _expand_home_inside_root(self, value: str) -> str | None:
        root = self._root
        if value == "~":
            return root
        if value.startswith("~/"):
            return root + value[1:]
        if os.sep != "/" and value.startswith("~\\"):
            return root + value[1:]
        if value.startswith("~"):
            return None
        return value

    def _is_within_root(self, path: str) -> bool:
        try:
            common = os.path.commonpath([self._root, path])
        except ValueError:
            return False
        return os.path.normcase(common) == self._root_key

    def _child_env(self, cwd: str) -> dict[str, str]:
        env = {
            key: os.environ[key] for key in _ENV_ALLOWLIST if key in os.environ
        }
        env.setdefault("PATH", os.defpath)
        root = self._root
        env["HOME"] = root
        env["TMPDIR"] = root
        env["TMP"] = root
        env["TEMP"] = root
        env["PWD"] = cwd
        return env

    def _spawn_process(
        self, invocation: _Invocation, cwd: str, started: float
    ) -> SandboxResult:
        executable = invocation.tokens[0]
        try:
            proc = subprocess.Popen(
                invocation.command,
                shell=invocation.shell,
                cwd=cwd,
                env=self._child_env(cwd),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=(os.name == "posix"),
            )
        except (FileNotFoundError, NotADirectoryError):
            return self._spawn_error(
                127,
                f"sandbox: executable not found: {executable}",
                started,
            )
        except PermissionError:
            return self._spawn_error(
                126,
                f"sandbox: permission denied: {executable}",
                started,
            )
        except OSError as exc:
            return self._spawn_error(
                1,
                f"sandbox: could not execute {executable}: {exc}",
                started,
            )

        limit = self.config.max_output_bytes
        stdout_capture = _BoundedOutput(limit)
        stderr_capture = _BoundedOutput(limit)
        stdout_stream = proc.stdout
        stderr_stream = proc.stderr
        assert stdout_stream is not None and stderr_stream is not None
        threads = [
            threading.Thread(
                target=_drain_stream,
                args=(stdout_stream, stdout_capture),
                daemon=True,
            ),
            threading.Thread(
                target=_drain_stream,
                args=(stderr_stream, stderr_capture),
                daemon=True,
            ),
        ]
        for thread in threads:
            thread.start()

        timed_out = False
        reason: str | None = None
        try:
            proc.wait(timeout=self.config.timeout_seconds)
            exit_code = proc.returncode if proc.returncode is not None else 1
        except subprocess.TimeoutExpired:
            self._kill_process_group(proc)
            timed_out = True
            reason = (
                f"wall-clock timeout after "
                f"{self.config.timeout_seconds:g}s"
            )
            try:
                proc.wait(timeout=_POST_KILL_DRAIN_SECONDS)
            except subprocess.TimeoutExpired:
                pass
            exit_code = TIMEOUT_EXIT_CODE

        for thread in threads:
            thread.join(timeout=_POST_KILL_DRAIN_SECONDS)
        for stream in (stdout_stream, stderr_stream):
            try:
                stream.close()
            except (OSError, ValueError):
                pass

        stdout_chunk, stdout_truncated = stdout_capture.finish()
        stderr_chunk, stderr_truncated = stderr_capture.finish()
        return self._completed_result(
            exit_code,
            stdout_chunk,
            stderr_chunk,
            stdout_truncated or stderr_truncated,
            timed_out,
            reason,
            started,
        )

    def _kill_process_group(self, proc: subprocess.Popen[bytes]) -> None:
        if os.name == "posix":
            try:
                if os.getpgid(proc.pid) == proc.pid:
                    os.killpg(proc.pid, signal.SIGKILL)
            except (AttributeError, OSError):
                pass
        try:
            proc.kill()
        except OSError:
            pass

    def _completed_result(
        self,
        exit_code: int,
        stdout_chunk: bytes,
        stderr_chunk: bytes,
        truncated: bool,
        timed_out: bool,
        reason: str | None,
        started: float,
    ) -> SandboxResult:
        return SandboxResult(
            exit_code=exit_code,
            stdout=stdout_chunk.decode("utf-8", errors="replace"),
            stderr=stderr_chunk.decode("utf-8", errors="replace"),
            truncated=truncated,
            timed_out=timed_out,
            denied=False,
            reason=reason,
            duration_ms=self._elapsed_ms(started),
        )

    def _spawn_error(
        self, exit_code: int, stderr: str, started: float
    ) -> SandboxResult:
        return SandboxResult(
            exit_code=exit_code,
            stdout="",
            stderr=stderr,
            truncated=False,
            timed_out=False,
            denied=False,
            reason=None,
            duration_ms=self._elapsed_ms(started),
        )

    def _denied_result(self, reason: str, started: float) -> SandboxResult:
        return SandboxResult(
            exit_code=DENIED_EXIT_CODE,
            stdout="",
            stderr="",
            truncated=False,
            timed_out=False,
            denied=True,
            reason=reason,
            duration_ms=self._elapsed_ms(started),
        )

    def _elapsed_ms(self, started: float) -> float:
        return round((time.perf_counter() - started) * 1000.0, 3)


__all__ = ["SHELL_METACHARS", "Sandbox"]
