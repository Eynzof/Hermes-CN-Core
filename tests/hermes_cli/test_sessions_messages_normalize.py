"""Regression for #105 (CN fork P-088 / P-102): the sessions endpoint's message list is
normalized before display — metadata-only rows are dropped and a merged model-switch
marker + ask row becomes the user's own message."""

from hermes_cli.message_normalize import normalize_session_messages

_MARKER = (
    "[System: The active model for this chat has changed to gpt-5 via provider openai. "
    "From this point forward, use this runtime metadata when answering questions "
    "about what model/provider is active.]"
)


def test_merged_model_switch_row_keeps_the_ask_and_loses_the_display_kind():
    rows = [
        {"role": "user", "content": f"{_MARKER}\n\nplease explain this",
         "display_kind": "model_switch"},
        {"role": "assistant", "content": "sure"},
    ]

    normalized = normalize_session_messages(rows)

    assert normalized[0]["content"] == "please explain this"
    assert normalized[0]["display_kind"] is None
    assert normalized[1] == rows[1]


def test_marker_only_row_is_dropped():
    rows = [
        {"role": "user", "content": _MARKER},
        {"role": "assistant", "content": "hello"},
    ]

    normalized = normalize_session_messages(rows)

    assert normalized == [{"role": "assistant", "content": "hello"}]


def test_non_user_rows_pass_through_unchanged():
    rows = [{"role": "assistant", "content": _MARKER}]

    assert normalize_session_messages(rows) == rows


def test_list_content_with_marker_part_is_normalized():
    rows = [
        {"role": "user", "content": [
            {"type": "text", "text": _MARKER},
            {"type": "text", "text": "the real question"},
        ]},
    ]

    normalized = normalize_session_messages(rows)

    assert normalized == [
        {"role": "user", "content": [{"type": "text", "text": "the real question"}]},
    ]