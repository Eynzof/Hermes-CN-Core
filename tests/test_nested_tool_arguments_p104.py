"""CN fork P-104 (Desktop #554): peel redundant ``arguments`` wrappers."""

import orjson
from unittest.mock import patch

from model_tools import handle_function_call, unwrap_nested_arguments

TERMINAL_LIKE = {"parameters": {"properties": {"command": {"type": "string"}}}}
TAKES_ARGUMENTS = {"parameters": {"properties": {"arguments": {"type": "object"}}}}


def test_unwraps_several_layers():
    nested = {"arguments": {"arguments": {"arguments": {"command": "ls"}}}}
    assert unwrap_nested_arguments(nested, TERMINAL_LIKE) == {"command": "ls"}


def test_unwraps_json_string_layer():
    nested = {"arguments": '{"command": "ls"}'}
    assert unwrap_nested_arguments(nested, TERMINAL_LIKE) == {"command": "ls"}


def test_leaves_real_arguments_parameter_alone():
    payload = {"arguments": {"x": 1}}
    assert unwrap_nested_arguments(payload, TAKES_ARGUMENTS) is payload


def test_leaves_other_shapes_alone():
    for payload in (
        {"command": "ls"},
        {"arguments": {"command": "ls"}, "timeout": 5},
        {"arguments": "not json"},
        {"arguments": [1, 2]},
    ):
        assert unwrap_nested_arguments(payload, TERMINAL_LIKE) is payload
    assert unwrap_nested_arguments({"arguments": {"a": 1}}, None) == {"arguments": {"a": 1}}


def test_dispatch_receives_unwrapped_args():
    seen = {}

    def fake_dispatch(name, args, **kwargs):
        seen["args"] = args
        return '{"ok":true}'

    # [CN-fork] P-104: v0.23.6 dispatches through tools.calls.
    with patch("tools.calls.registry.dispatch", side_effect=fake_dispatch):
        result = handle_function_call(
            "web_search",
            {"arguments": {"arguments": {"query": "hermes"}}},
            task_id="t-p104",
        )
    assert orjson.loads(result) == {"ok": True}
    assert seen["args"].get("query") == "hermes"
    assert "arguments" not in seen["args"]
