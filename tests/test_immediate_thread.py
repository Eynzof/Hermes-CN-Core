"""The shared immediate-thread fake: synchronous, and faithful to the Thread arguments.

Patching ``module.threading.Thread`` patches the global threading module, which is how
the fake reached ``subprocess.Popen``'s own pipe reader and broke it on CPython 3.15.
"""

import threading

from tests.immediate_thread import ImmediateThread


def test_forwards_args_and_kwargs():
    seen = {}

    def target(fh, buffer, *, mode=None):
        seen["fh"], seen["buffer"], seen["mode"] = fh, buffer, mode

    thread = ImmediateThread(target=target, args=("handle", ["line"]), kwargs={"mode": "text"})
    thread.start()
    assert seen == {"fh": "handle", "buffer": ["line"], "mode": "text"}


def test_popen_reader_thread_signature_does_not_raise():
    """CPython 3.15 spawns ``Thread(target=self._readerthread, args=(fh, buffer))``."""
    import io

    calls = []

    def readerthread(fh, buffer):
        buffer.append(fh.read())
        calls.append(fh)

    thread = ImmediateThread(target=readerthread, args=(io.StringIO("output"), []))
    thread.start()
    assert calls and calls[0].closed is False


def test_is_synchronous_and_joinable():
    done = []
    thread = ImmediateThread(target=lambda: done.append(True))
    assert done == []
    thread.start()
    assert done == [True]
    assert thread.is_alive() is False
    assert thread.join(timeout=1) is None
    assert thread.ident == threading.get_ident()


def test_thread_surface_is_settable():
    thread = ImmediateThread(target=lambda: None, name="worker")
    thread.daemon = True
    thread.setName("renamed")
    assert thread.daemon is True and thread.getName() == "renamed" and thread.name == "renamed"