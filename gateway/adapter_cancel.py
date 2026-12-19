"""[CN-fork] P-134 (#266): keep an adapter's own ``CancelledError`` inside shutdown teardown.

A teardown step (``cancel_background_tasks()`` or ``disconnect()``) can raise a ``CancelledError``
that did not come from cancelling the shutdown task: seen with Feishu on bad credentials, root cause
not pinned down. It escaped ``_bounded_adapter_teardown``, the rest of the shutdown never ran, and
stopping or restarting the gateway waited for the 60-second watchdog. The shutdown task's own
cancellation still propagates. Ported from dev-fix ``34b3c92c800``.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from typing import Iterator

logger = logging.getLogger("gateway.run")


@contextmanager
def contain_adapter_cancel(what: str) -> Iterator[None]:
    """Log and swallow a ``CancelledError`` the adapter raised; re-raise when this task is being cancelled."""
    try:
        yield
    except asyncio.CancelledError:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise
        logger.warning("✗ %s raised CancelledError (from the adapter, not shutdown) - continuing", what)
