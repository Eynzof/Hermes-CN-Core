"""Single source of truth for the injected ``page`` API (host mirror + preamble).

``SPEC`` drives three consumers from one table:
1. preamble ``page.*`` validation (``_pb_validate_args``),
2. ``page.help`` text (``_pb_spec_help`` / ``_pb_spec_signature``),
3. host-side mirror validation (``validate_args`` raising ``ContractError``).
"""

from __future__ import annotations

from typing import Any

from tools.browser_use_pb_util import (
    PbRefused,
    _pb_check_readback_dict,
    _pb_spec_help,
    _pb_spec_signature,
    _pb_validate_args,
)


class ContractError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


_COORD = "Coordinate in the current coordinate_mode (model image pixels when model; CSS pixels when css)."
_TEXT = "Text to type (<=16000 chars)."

SPEC: dict[str, dict[str, Any]] = {
    "click": {
        "params": {
            "x": {"type": "num", "min": 0, "max": 16384},
            "y": {"type": "num", "min": 0, "max": 16384},
            "button": {"type": "str", "enum": ["left", "right", "middle"], "default": "left"},
            "count": {"type": "int", "min": 1, "max": 3, "default": 1},
        },
        "required": ["x", "y"],
        "kw_only": [],
        "doc": f"Click at a point. { _COORD } button left/right/middle, count 1..3. Checks viewport unchanged and host page guard.",
    },
    "type_text": {
        "params": {
            "text": {"type": "str", "max_len": 16000},
            "clear": {"type": "bool", "default": False},
            "temporary": {"type": "bool", "default": False},
        },
        "required": ["text"],
        "kw_only": ["temporary"],
        "doc": f"Type text into the currently focused control. {_TEXT} clear=True selects all first. temporary=True marks non-field search/filter input so it does not create readback suggestions.",
    },
    "clear_and_type": {
        "params": {
            "x": {"type": "num", "min": 0, "max": 16384},
            "y": {"type": "num", "min": 0, "max": 16384},
            "text": {"type": "str", "max_len": 16000},
            "temporary": {"type": "bool", "default": False},
        },
        "required": ["x", "y", "text"],
        "kw_only": ["temporary"],
        "doc": f"Click a point, press ControlOrMeta+A and replace with text (empty string clears). {_COORD} {_TEXT} Prefer this over repeated Backspace. Passwords must use browser_vault, not typed text.",
    },
    "fill_texts": {
        "params": {
            "fields": {"type": "fields"},
            "clear": {"type": "bool", "default": False},
            "temporary": {"type": "bool", "default": False},
        },
        "required": ["fields"],
        "kw_only": ["clear", "temporary"],
        "doc": "Fill multiple fields [(x, y, text), ...] or [{'x':..,'y':..,'text':..}, ...]. All fields are validated before any dispatch; each completed field increments commands. Avoid layout_sensitive batches where pickers, popups or reflow move later fields between items.",
    },
    "press": {
        "params": {"key": {"type": "str", "min_len": 1, "max_len": 64, "no_ctrl": True}},
        "required": ["key"],
        "kw_only": [],
        "doc": "Press a key or shortcut such as 'Enter', 'Tab', 'Escape', 'Control+A' (normalized to ControlOrMeta on host platform), 'Control+plus'. Key spec <=64 chars, modifier combos allowed.",
    },
    "scroll": {
        "params": {
            "x": {"type": "num", "min": 0, "max": 16384},
            "y": {"type": "num", "min": 0, "max": 16384},
            "dy": {"type": "num", "default": 0},
            "dx": {"type": "num", "default": 0},
        },
        "required": ["x", "y"],
        "kw_only": [],
        "doc": f"Scroll the wheel at (x, y); dx/dy within +-10000 and not both zero. {_COORD} Succeeding scroll immediately ends the batch with Checkpoint so next coordinates come from a fresh screenshot.",
    },
    "drag": {
        "params": {
            "x": {"type": "num", "min": 0, "max": 16384},
            "y": {"type": "num", "min": 0, "max": 16384},
            "to_x": {"type": "num", "min": 0, "max": 16384},
            "to_y": {"type": "num", "min": 0, "max": 16384},
        },
        "required": ["x", "y", "to_x", "to_y"],
        "kw_only": [],
        "doc": f"Drag from (x, y) to (to_x, to_y) with 12 intermediate mouse moves and button release, verifying viewport unchanged. {_COORD}",
    },
    "wait": {
        "params": {"seconds": {"type": "num", "min": 0, "max": 10}},
        "required": ["seconds"],
        "kw_only": [],
        "doc": "Wait 0..10 seconds, checking batch deadline every 0.25s. Counted separately in waits, never in commands. Checkpoint after waits that accompany navigation.",
    },
    "navigate": {
        "params": {"url": {"type": "str", "min_len": 1, "max_len": 8192}},
        "required": ["url"],
        "kw_only": [],
        "doc": "Navigate to an http/https URL (file:, javascript:, data: refused with unsupported_scheme). Checks URL policy and route consistency on the host policy gate before Page.navigate, then ends the batch with Checkpoint.",
    },
    "dialog": {
        "params": {
            "action": {"type": "str", "default": "status", "max_len": 32},
            "accept": {"type": "optional_bool", "default": None},
            "prompt_text": {"type": "optional_str", "default": None, "max_len": 4000},
            "dialog_id": {"type": "optional_str", "default": None, "max_len": 200},
        },
        "required": [],
        "kw_only": ["accept", "prompt_text", "dialog_id"],
        "doc": "Handle native JS dialogs via host supervisor. action='status' (read-only list of pending_dialogs); accept=True or accept=False (explicit bool, optionally with action='respond') or action='accept'/'dismiss' maps to supervisor accept/dismiss. accept=True may include prompt_text (<=4000 chars). Never accept beforeunload unless user asked to leave.",
    },
    "upload": {
        "params": {
            "x": {"type": "num", "min": 0, "max": 16384},
            "y": {"type": "num", "min": 0, "max": 16384},
            "files": {"type": "str_list", "max_items": 20},
            "work_id": {"type": "str", "min_len": 1, "max_len": 160, "non_blank": True},
            "mode": {"type": "str", "enum": ["input", "drop"], "default": "input"},
        },
        "required": ["x", "y", "files", "work_id"],
        "kw_only": ["mode"],
        "doc": f"Upload 1..20 files to the file input (or its label) at point (x, y) under work_id (1..160 chars). {_COORD} Only mode='input' is supported in P3 (mode='drop' is refused unsupported_upload_mode). When upload_ledger is enabled the host checks allowed roots and dedup ledger first, only host-local browser filesystems are accepted, and unknown-effect uploads are blocked until host reconcile.",
    },
    "readback": {
        "params": {"values": {"type": "readback"}},
        "required": ["values"],
        "kw_only": [],
        "doc": "Record {label: str | list[str]} values verified in the PREVIOUS screenshot. Allowed only before any page action in this program (commands == 0); after an action returns accepted=False without recording.",
    },
    "log": {
        "params": {"value": {"type": "any_json"}},
        "required": ["value"],
        "kw_only": [],
        "doc": "Record a JSON-serializable value (no NaN/Inf) into the batch receipt log (first 10 items per batch, each <=8000 JSON chars). Never log secrets or passwords.",
    },
    "checkpoint": {
        "params": {},
        "required": [],
        "kw_only": [],
        "doc": "End this batch immediately with Checkpoint and request one fresh host viewport observation.",
    },
    "todo": {
        "params": {"text": {"type": "str", "max_len": 480}},
        "required": ["text"],
        "kw_only": [],
        "doc": "Set remaining-work note (<=480 chars; '' clears). Persisted to progress.json; never treated as completion evidence.",
    },
    "budget": {
        "params": {},
        "required": [],
        "kw_only": [],
        "doc": "Return {requests: page calls made so far in this program} plus batch-pre requests_left and reserved whenever max_requests > 0 (present even in the quiet budget period).",
    },
    "help": {
        "params": {"topic": {"type": "str", "max_len": 120, "default": ""}},
        "required": [],
        "kw_only": [],
        "doc": "Show help index (topic='') or one verb's signature and rules; also 'ctx' and 'state'. Unknown topics return the index with a notice.",
    },
}

RESERVED_CTX_KEYS = ("budget", "frame_sha256", "url", "viewport", "progress", "handoff", "recovery")


def format_signature(verb: str) -> str:
    return _pb_spec_signature(SPEC, verb)


def help_text(topic: str, coordinate_mode: str = "model", visual: bool = True) -> str:
    return _pb_spec_help(SPEC, topic, coordinate_mode, visual)


def validate_args(verb: str, args: tuple | list = (), kwargs: dict | None = None) -> dict:
    try:
        return _pb_validate_args(SPEC, verb, tuple(args), dict(kwargs or {}))
    except PbRefused as exc:
        raise ContractError(exc.code, exc.message) from None


def validate_readback_values(values: Any) -> dict:
    try:
        return _pb_check_readback_dict(values)
    except PbRefused as exc:
        raise ContractError("invalid_readback", exc.message) from None
