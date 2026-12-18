from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path

import pytest

from jsonrpc_stdio import StdioTransport, parse_request


def _serve(payload: bytes, handler=None) -> tuple[list[object], str]:  # type: ignore[no-untyped-def]
    if handler is None:
        def handler(method: str, params: object) -> object:
            return {"method": method, "params": params}

    stdout = BytesIO()
    StdioTransport(handler, BytesIO(payload), stdout).serve()
    body = stdout.getvalue().decode("utf-8")
    lines = [line for line in body.splitlines() if line]
    return [json.loads(line) for line in lines], body


def test_overflow_id_is_invalid_request_and_stream_continues() -> None:
    payload = (
        b'{"jsonrpc":"2.0","id":1e400,"method":"demo.echo"}\n'
        b'{"jsonrpc":"2.0","id":2,"method":"demo.echo"}\n'
    )
    responses, _ = _serve(payload)
    assert responses[0] == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32600, "message": "Invalid Request"},
    }
    assert responses[1]["id"] == 2
    assert responses[1]["result"] == {"method": "demo.echo", "params": {}}


def test_surrogate_id_is_invalid_request_without_crashing() -> None:
    payload = (
        b'{"jsonrpc":"2.0","id":"\\ud800","method":"demo.echo"}\n'
        b'{"jsonrpc":"2.0","id":2,"method":"demo.echo"}\n'
    )
    responses, _ = _serve(payload)
    assert responses[0]["error"]["code"] == -32600
    assert responses[0]["id"] is None
    assert responses[1]["id"] == 2


def test_handler_surrogate_result_and_message_are_mapped_safely() -> None:
    def handler(method: str, params: object) -> object:
        if method == "surrogate":
            return "\ud800"
        raise RuntimeError("unexpected")

    payload = (
        b'{"jsonrpc":"2.0","id":1,"method":"surrogate"}\n'
        b'{"jsonrpc":"2.0","id":2,"method":"invalid"}\n'
    )
    responses, _ = _serve(payload, handler)
    assert responses[0]["id"] == 1
    assert responses[0]["error"]["code"] == -32603
    assert responses[1]["id"] == 2
    assert responses[1]["error"]["code"] == -32603


def test_invalid_params_with_surrogate_message_is_safe() -> None:
    def handler(method: str, params: object) -> object:
        from jsonrpc_stdio.transport import InvalidParams

        raise InvalidParams("\ud800")

    responses, _ = _serve(
        b'{"jsonrpc":"2.0","id":7,"method":"x"}\n', handler
    )
    assert responses[0]["id"] == 7
    assert responses[0]["error"]["code"] == -32602


def test_batch_keeps_valid_responses_when_one_item_is_invalid() -> None:
    payload = (
        b'[{"jsonrpc":"2.0","id":1e400,"method":"a"},'
        b'{"jsonrpc":"2.0","id":2,"method":"b"}]\n'
    )
    responses, _ = _serve(payload)
    assert len(responses) == 1
    batch = responses[0]
    assert isinstance(batch, list)
    assert len(batch) == 2
    assert batch[0]["error"]["code"] == -32600
    assert batch[1]["id"] == 2


def test_parse_request_marks_nonfinite_params_invalid() -> None:
    document = parse_request(
        b'{"jsonrpc":"2.0","id":1,"method":"x","params":{"n":1e400}}\n'
    )
    assert document.items[0].__class__.__name__ == "InvalidRequest"
