"""A ``threading.Thread`` stand-in that runs its target synchronously.

Tests patch ``module.threading.Thread`` to make a background task observable
without a rendezvous. ``module.threading`` *is* the global threading module, so
the patch also reaches ``subprocess``: CPython spawns its pipe reader with
``threading.Thread(target=self._readerthread, args=(fh, buffer))`` and its stdin
writer with ``args=(input,)``. A fake that accepts only ``target`` therefore
dies with ``TypeError: Popen._readerthread() missing 2 required positional
arguments: 'fh' and 'buffer'`` before the test's subject runs.

So: forward ``args``/``kwargs`` (and ``group``/``name``/``daemon``), and expose
the Thread surface product code actually reads (``daemon``, ``name``, ``join``,
``is_alive``, ``ident``). Not a ``threading.Thread`` subclass on purpose — the
point is to replace the class, and a subclass would keep the real machinery.
"""

from __future__ import annotations

import threading


class ImmediateThread:
    """Run ``target(*args, **kwargs)`` inside ``start()``; ``join()`` is a no-op."""

    def __init__(
        self,
        group=None,
        target=None,
        name=None,
        args=(),
        kwargs=None,
        *,
        daemon=None,
    ):
        self._target = target
        self._args = tuple(args)
        self._kwargs = dict(kwargs or {})
        self._name = name
        self._ident = None
        self._started = False
        # Plain attributes: product code sets ``thread.daemon = True`` after
        # constructing the thread, exactly as it would on a real Thread.
        self.daemon = bool(daemon)
        self.name = name or "ImmediateThread"

    def start(self) -> None:
        """Run the target here and now (the body is complete when start returns)."""
        self._started = True
        self._ident = threading.get_ident()
        self.run()

    def run(self) -> None:
        if self._target is not None:
            self._target(*self._args, **self._kwargs)

    def join(self, timeout=None) -> None:
        """Nothing to wait for: the target already finished."""

    def is_alive(self) -> bool:
        return False

    @property
    def ident(self):
        return self._ident

    @property
    def native_id(self):
        return self._ident

    def getName(self):
        return self.name

    def setName(self, name) -> None:
        self.name = name

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<ImmediateThread({self.name})>"