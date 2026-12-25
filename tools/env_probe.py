"""Local-environment toolchain probe for the system prompt: when the terminal backend
is local, one deterministic line about Python tooling (python3/python versions, missing
pip, pip bound to another Python, PEP 668) so models don't discover it by hitting
walls. Cached per effective PATH/venv (one process can serve sessions with different
client PATHs); "" when clean. Remote backends are skipped (the sandbox has its own
probe in agent/prompt_builder). Toggle: ``agent.environment_probe`` in config.yaml."""

from __future__ import annotations


import logging
import os
import shutil
import subprocess
import tempfile
import threading
from collections import OrderedDict
from contextvars import ContextVar
from typing import Optional

from hermes_cli._subprocess_compat import windows_hide_flags

logger = logging.getLogger(__name__)

# Concurrency model: ONE background worker per (effective PATH, VIRTUAL_ENV) slot;
# each slot's ``done`` Event signals completion. Callers block at most
# ``_PROBE_WAIT_TIMEOUT`` s then fail open with "" — a stuck probe (e.g. a Windows pipe
# wedged by an orphaned pip descendant) can degrade only the probe line, never
# system-prompt construction.
# Module-level cache keyed by (effective_path, VIRTUAL_ENV) because one gateway process
# serves sessions whose client_env carries different PATHs / venvs. See #67964.
_CACHE_LOCK = threading.Lock()
_MAX_PATH_CACHE = 16
_PROBE_GEN = 0  # bumped on reset so a stale worker can't publish into the fresh generation
_PROBE_WAIT_TIMEOUT = 10.0  # healthy runtime ~0.5s
# Kept for compatibility with tests that wait on the most recent probe's completion.
_PROBE_DONE = threading.Event()
# The most recent slot's worker thread (None until one starts / after a reset). Kept
# module-level for callers that inspect the single-worker contract; each slot owns its own.
_PROBE_THREAD: Optional[threading.Thread] = None

# (effective env, effective PATH) for the probe currently running in this context.
_PROBE_ENV: ContextVar[Optional[tuple[dict[str, str], str]]] = ContextVar("env_probe_env", default=None)


class _ProbeSlot:
    """One cached probe result (or in-flight probe) for a PATH/venv key."""

    __slots__ = ("done", "gen", "line", "thread", "timed_out")

    def __init__(self, gen: int):
        self.gen = gen
        self.done = threading.Event()
        self.line: Optional[str] = None
        self.thread: Optional[threading.Thread] = None
        self.timed_out = False


_probe_cache: OrderedDict[tuple[str, str], _ProbeSlot] = OrderedDict()


# Keep in sync with agent/prompt_builder.py:_REMOTE_TERMINAL_BACKENDS.
# Duplicated rather than imported to avoid a circular import.
_REMOTE_BACKENDS = frozenset({
    "docker", "modal", "daytona", "ssh", "managed_modal",
    "vercel_sandbox",
})


def _plugin_backend_is_remote(backend: str) -> bool:
    """Whether a plugin-registered terminal backend is remote (fail-soft)."""
    if not backend or backend in _REMOTE_BACKENDS or backend == "local":
        return False
    try:
        from agent.terminal_env_registry import provider_flag

        return bool(provider_flag(backend, "is_remote", False))
    except Exception:
        return False


def _env_value(env: dict[str, str], name: str) -> str:
    """Case-insensitive environment variable lookup (Windows uses ``Path``/``PATH``)."""
    target = name.upper()
    for key, value in env.items():
        if key.upper() == target:
            return str(value or "")
    return ""


def _ambient_path() -> str:
    """The gateway process's own PATH (case-insensitive key on Windows)."""
    return _env_value(dict(os.environ), "PATH")


def _effective_probe_env() -> tuple[dict[str, str], str]:
    """The environment the session's terminal tool will see: ambient env overlaid with the
    bound client_env scope's toolchain (PATH, VIRTUAL_ENV, ...) when a session is active."""
    env = dict(os.environ)
    try:
        from agent.session_client_env import toolchain_environ
        overlaid = toolchain_environ(env)
        if overlaid:
            env = overlaid
    except Exception:  # health: allow BLE001, S110 -- no bound session/client env means ambient env
        pass
    return env, _env_value(env, "PATH")


def _path_overridden(path: str) -> bool:
    """True when the bound session's PATH differs from this process's ambient PATH."""
    return bool(path) and path != _ambient_path()


def _run(cmd: list[str], timeout: float = 3.0, *, env: Optional[dict[str, str]] = None) -> tuple[int, str, str]:
    """Run a short subprocess -> (returncode, stdout, stderr); failures (binary
    missing, timeout, OSError) return (-1, "", "<reason>"). Output goes through temp
    files, not pipes, so ``timeout`` bounds the *whole* call even on native Windows: a
    console-script launcher (``pip.exe``) can spawn a descendant that inherits the
    captured handles and outlives its parent; with OS pipes ``communicate()``'s reader
    threads block until that grandchild closes the write end (a warm probe could hang
    ~28 min holding ``_CACHE_LOCK``). Temp files make ``wait()`` cover only the child."""
    try:
        with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
            try:
                result = subprocess.run(
                    cmd, stdout=out_f, stderr=err_f, timeout=timeout, check=False,
                    # CREATE_NO_WINDOW (0 on POSIX): pythonw hosts would flash a console
                    stdin=subprocess.DEVNULL, creationflags=windows_hide_flags(),
                    **({"env": env} if env is not None else {}))
            except subprocess.TimeoutExpired:
                return -1, "", "timeout"
            out_f.seek(0)
            err_f.seek(0)
            return (result.returncode, out_f.read().decode("utf-8", "replace").strip(),
                    err_f.read().decode("utf-8", "replace").strip())
    except FileNotFoundError:
        return -1, "", "not found"
    except OSError as exc:
        return -1, "", f"oserror: {exc}"


def _which(binary: str) -> Optional[str]:
    """``shutil.which`` against the session's effective PATH (plain when unchanged)."""
    ctx = _PROBE_ENV.get()
    if ctx is not None and _path_overridden(ctx[1]):
        return shutil.which(binary, path=ctx[1])
    return shutil.which(binary)


def _py_out(binary: str, *args: str) -> Optional[str]:
    """stdout of ``<binary> *args`` when the binary is on PATH and exits 0, else None."""
    if _which(binary) is None:
        return None
    ctx = _PROBE_ENV.get()
    if ctx is not None:
        rc, out, _err = _run([binary, *args], env=ctx[0])
    else:
        rc, out, _err = _run([binary, *args])
    return out if rc == 0 else None


def _python_version_of(binary: str) -> Optional[str]:
    """Return a short version string like ``3.12.4`` for ``binary``, or None."""
    code = "import sys; print('.'.join(map(str, sys.version_info[:3])))"
    return _py_out(binary, "-c", code) or None


def _has_pip_module(binary: str) -> bool:
    """True if ``<binary> -m pip --version`` succeeds."""
    return _py_out(binary, "-m", "pip", "--version") is not None


def _detect_pep668(binary: str) -> bool:
    """True when ``<binary>`` is PEP-668 externally-managed (``EXTERNALLY-MANAGED``
    marker next to the stdlib, as Debian/Ubuntu ship)."""
    code = ("import os; print('yes' if os.path.exists(os.path.join("
            "os.path.dirname(os.__file__), 'EXTERNALLY-MANAGED')) else 'no')")
    return (_py_out(binary, "-c", code) or "").strip() == "yes"


def _pip_python_version() -> Optional[str]:
    """If ``pip`` is on PATH, the Python version it's bound to — the trailing
    ``(python X.Y)`` of ``pip --version`` (e.g. ``"3.12"``), else None."""
    out = _py_out("pip", "--version") or ""
    if "(python " in out and out.endswith(")"):
        return out.rsplit("(python ", 1)[1][:-1].strip()
    return None


def _resolve_terminal_backend() -> str:
    """Scope-aware terminal backend name (``local`` when unresolvable)."""
    try:
        from tools.terminal_scope import terminal_env

        return (terminal_env("TERMINAL_ENV") or "local").strip().lower()
    except Exception:  # never let policy resolution break prompt building
        logger.debug("terminal backend resolution failed", exc_info=True)
        return "local"


def _build_probe_line() -> str:
    """Build the one-liner; "" when nothing notable is detected — the goal is to
    save the model from an avoidable wall, not narrate a healthy environment."""
    ctx = _PROBE_ENV.get()
    session_env = ctx[0] if ctx is not None else {}
    py3_ver = _python_version_of("python3")
    py_ver = _python_version_of("python")  # for systems with a `python` alias
    py3_has_pip = _has_pip_module("python3") if py3_ver else False
    py_has_pip = _has_pip_module("python") if (py3_ver is None and py_ver) else False
    pip_bound_to = _pip_python_version()
    py3_pep668 = _detect_pep668("python3") if py3_ver else False
    py_pep668 = _detect_pep668("python") if (py3_ver is None and py_ver) else False
    # Effective PATH (client_env-aware): the probe reports the environment the model sees
    # in the terminal tool, whose PATH includes the Hermes-managed bin via local.py.
    has_uv = _which("uv") is not None
    venv = _env_value(session_env, "VIRTUAL_ENV").strip()

    # pip bound to another interpreter than the primary one the model will call.
    primary_ver = py3_ver or py_ver
    mismatch = bool(pip_bound_to and primary_ver and not primary_ver.startswith(pip_bound_to))
    if py3_ver is not None and py3_has_pip and not mismatch and (not py3_pep668 or has_uv):
        return ""
    if py3_ver is None and py_ver is not None and py_has_pip and not mismatch and (not py_pep668 or has_uv):
        # On Windows/venvs only `python` exists; do not omit it as broken — just report it.
        pass
    # Compact factual summary; ONE line so it doesn't dominate the prompt.
    bits: list[str] = []
    if py3_ver:
        bits.append(f"python3={py3_ver}" + ("" if py3_has_pip else " (no pip module)"))
    else:
        bits.append("python3=missing")
    if py_ver and py_ver != py3_ver:
        suffix = " (venv)" if venv and not py3_ver else ""
        suffix += "" if (py3_ver or py_has_pip) else " (no pip module)"
        bits.append(f"python={py_ver}{suffix}")
    elif not py_ver and py3_ver:
        # Common on Debian/Ubuntu — stop the model typing `python`.
        bits.append("python=missing (use python3)")
    if pip_bound_to:
        if mismatch:
            bits.append(f"pip→python{pip_bound_to} (mismatch)")
        elif not py3_has_pip and not py_has_pip:
            bits.append(f"pip→python{pip_bound_to}")  # pip script works, `-m pip` doesn't
    elif not py3_has_pip and not py_has_pip:
        # (when `pip` is off PATH but `python -m pip` works, say nothing)
        bits.append("pip=missing")
    if py3_pep668 or py_pep668:
        bits.append("PEP 668=yes (use venv or uv)")
    if has_uv:
        bits.append("uv=installed")
    return "Python toolchain: " + ", ".join(bits) + "."


def _cache_key(effective_env: dict[str, str], effective_path: str) -> tuple[str, str]:
    return effective_path, _env_value(effective_env, "VIRTUAL_ENV")


def _slot_for(key: tuple[str, str]) -> _ProbeSlot:
    """The fresh cache slot for *key*, creating it and evicting the oldest beyond the cap."""
    with _CACHE_LOCK:
        slot = _probe_cache.get(key)
        if slot is not None and slot.gen == _PROBE_GEN:
            _probe_cache.move_to_end(key)
            return slot
        slot = _ProbeSlot(_PROBE_GEN)
        _probe_cache[key] = slot
        _probe_cache.move_to_end(key)
        while len(_probe_cache) > _MAX_PATH_CACHE:
            _probe_cache.popitem(last=False)
        return slot


def _ensure_slot_started(slot: _ProbeSlot, effective_env: dict[str, str], effective_path: str) -> None:
    """Start the probe worker for *slot* if it isn't running and hasn't finished."""
    global _PROBE_THREAD
    with _CACHE_LOCK:
        if slot.done.is_set() or (slot.thread is not None and slot.thread.is_alive()):
            return
        _PROBE_DONE.clear()
        slot.thread = threading.Thread(
            target=_probe_worker, args=(slot, effective_env, effective_path),
            name="env-probe", daemon=True)
        _PROBE_THREAD = slot.thread
        slot.thread.start()


def get_environment_probe_line(*, force_refresh: bool = False) -> str:
    """Return the cached probe line for the caller's effective PATH/venv (building it on
    first call for that key); "" when the environment is clean, so the prompt assembler
    drops the section. Waits at most ``_PROBE_WAIT_TIMEOUT`` on the worker, then fails open
    with "". ``force_refresh`` is for tests.

    A wedged probe subprocess (#67964) therefore can never block system-prompt construction — at worst the
    toolchain line is absent from prompts built while the probe is stuck.
    """
    if force_refresh:
        _reset_cache_for_tests()
    # Resolve the backend and environment HERE, in the caller's context: under gateway
    # multiplexing the routed profile's backend and the session's client_env PATH live in
    # per-turn context that the worker thread does not inherit. Remote backends answer ""
    # without consulting the cache — the cached line describes the HOST toolchain.
    # See #68559.
    backend = _resolve_terminal_backend()
    if backend in _REMOTE_BACKENDS or _plugin_backend_is_remote(backend):
        return ""
    effective_env, effective_path = _effective_probe_env()
    slot = _slot_for(_cache_key(effective_env, effective_path))
    if slot.done.is_set():
        return slot.line or ""
    _ensure_slot_started(slot, effective_env, effective_path)
    with _CACHE_LOCK:
        wait_timeout = 0.05 if slot.timed_out else _PROBE_WAIT_TIMEOUT
    if not slot.done.wait(timeout=wait_timeout):
        # Probe stuck or pathologically slow: the line is a nice-to-have,
        # blocking prompt construction is an outage. Fail open.
        should_warn = False
        with _CACHE_LOCK:
            if not slot.timed_out:
                slot.timed_out = True
                should_warn = True
        if should_warn:
            logger.warning(
                "env_probe did not finish within %.0fs; building the system "
                "prompt without the Python toolchain line", _PROBE_WAIT_TIMEOUT)
        return ""
    return slot.line or ""


def _probe_worker(slot: _ProbeSlot, effective_env: dict[str, str], effective_path: str) -> None:
    """Body of a probe thread — computes and publishes the slot's line."""
    token = _PROBE_ENV.set((effective_env, effective_path))
    try:
        line = _build_probe_line()
    except Exception as exc:  # never let probe failure propagate
        logger.debug("env_probe failed: %s", exc)
        line = ""
    finally:
        _PROBE_ENV.reset(token)
    with _CACHE_LOCK:
        if slot.gen != _PROBE_GEN:
            # Superseded by a reset (tests): unblock any waiter on this detached
            # slot without touching the fresh generation or _PROBE_DONE.
            slot.line = ""
            slot.done.set()
            return
        slot.line = line
        slot.done.set()
        _PROBE_DONE.set()


def warm_environment_probe_async() -> None:
    """Start the probe in the background so the first system-prompt build doesn't
    pay the ~0.5s of subprocess calls on the time-to-first-token path. Idempotent;
    ``get_environment_probe_line`` waits (bounded) on the same worker."""
    try:
        backend = _resolve_terminal_backend()
        if backend in _REMOTE_BACKENDS or _plugin_backend_is_remote(backend):
            return
    except Exception:  # health: allow BLE001, S110 -- warming is best-effort
        pass
    effective_env, effective_path = _effective_probe_env()
    slot = _slot_for(_cache_key(effective_env, effective_path))
    _ensure_slot_started(slot, effective_env, effective_path)


def _reset_cache_for_tests() -> None:
    """Test helper — clear the cache between probe scenarios."""
    global _PROBE_GEN, _PROBE_THREAD
    with _CACHE_LOCK:
        _probe_cache.clear()
        _PROBE_DONE.clear()
        _PROBE_THREAD = None
        _PROBE_GEN += 1
