from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import TextIO

from .span import GenAISpan


class JSONLExporter:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.exported = 0
        self.errors = 0
        self.last_error = ""
        self._lock = threading.Lock()
        self._handle: TextIO | None = None

    def export(self, span: GenAISpan) -> bool:
        with self._lock:
            try:
                line = json.dumps(
                    span.to_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
            except Exception as exc:
                # The harness must keep running even when telemetry storage fails.
                self._record_failure(exc)
                return False
            try:
                if self._handle is None:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    self._handle = self.path.open("a", encoding="utf-8")
                self._handle.write(line + "\n")
                self._handle.flush()
            except Exception as exc:
                self._close_handle()
                self._record_failure(exc)
                return False
            self.exported += 1
            return True

    def close(self) -> None:
        with self._lock:
            self._close_handle()

    def _close_handle(self) -> None:
        handle = self._handle
        self._handle = None
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass

    def _record_failure(self, exc: Exception) -> None:
        self.errors += 1
        self.last_error = f"{type(exc).__name__}: {exc}"
        print(
            f"[otel] JSONL export failed for {self.path}: {self.last_error}",
            file=sys.stderr,
        )
