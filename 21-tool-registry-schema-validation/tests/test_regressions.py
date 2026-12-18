from __future__ import annotations

from tool_registry import ToolRegistry


def test_validation_error_does_not_alias_registered_schema() -> None:
    registry = ToolRegistry()

    def handler(value: object) -> object:
        return value

    registry.register("choose", {"enum": ["a"]}, handler)
    errors = registry.validate("choose", "b")
    assert isinstance(errors, list)
    expected = errors[0].expected
    assert isinstance(expected, list)
    expected.append("b")
    assert isinstance(registry.validate("choose", "b"), list)

    errors = registry.validate("choose", "b")
    assert isinstance(errors, list)
    payload = errors[0].to_dict()
    payload_expected = payload["expected"]
    assert isinstance(payload_expected, list)
    payload_expected.append("b")
    assert isinstance(registry.validate("choose", "b"), list)
