"""Symlink-safe spill creation helpers (tools-namespace facade over ``utils.spill_safety``)."""

from __future__ import annotations

from utils.spill_safety import (
    ensure_owned_private_dir,
    ensure_spill_dir,
    open_exclusive,
    write_bytes_exclusive,
    write_text_exclusive,
)

__all__ = [
    "ensure_owned_private_dir",
    "ensure_spill_dir",
    "open_exclusive",
    "write_bytes_exclusive",
    "write_text_exclusive",
]
