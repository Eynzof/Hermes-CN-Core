"""[CN-fork] P-119: fail the runtime build if the frozen runtime leaves processes behind or keeps starting itself.

Run by a separate Python, not by the runtime: ``python scripts/smoke_runtime_no_respawn.py <runtime binary>``.

0.23.6-cn.1 was held back because every start left a detached helper that the CLI could not parse; the helper booted,
started the next one and exited, without end. Each command here must exit on its own, and afterwards no process of this
binary may exist for a full minute. A chain is cut by renaming the binary, which needs no process to be killed.
"""
import hashlib
import json
import ntpath
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path, PurePath

try:
    import psutil
except ImportError:
    psutil = None

SETTLE, WATCH, LIMIT = 20, 60, 25
IDLE_EXIT = 8  # seconds; the auto-started session owner must be gone well inside SETTLE


def verify_dashboard_rendezvous(lock_dir: Path, *, port: int, pid: int) -> None:
    """Assert the live dashboard published a non-empty host-serve.token and consistent host-serve.json."""
    token_path = lock_dir / "host-serve.token"
    record_path = lock_dir / "host-serve.json"
    if not token_path.is_file():
        raise RuntimeError(f"dashboard did not publish {token_path}")
    token = token_path.read_text(encoding="utf-8-sig").strip()
    if not token:
        raise RuntimeError(f"dashboard published an empty {token_path}")
    if not record_path.is_file():
        raise RuntimeError(f"dashboard did not publish {record_path}")
    try:
        record = json.loads(record_path.read_text(encoding="utf-8-sig"))
    except ValueError as exc:
        raise RuntimeError(f"{record_path} is not valid JSON: {exc}") from exc
    if not isinstance(record, dict):
        raise RuntimeError(f"{record_path} must contain a JSON object")
    expected_fp = hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()[:16]
    if record.get("role") != "serve" or record.get("port") != port or record.get("pid") != pid:
        raise RuntimeError(
            f"{record_path} identity mismatch: expected role=serve port={port} pid={pid}, got {record!r}"
        )
    if record.get("tokenFingerprint") != expected_fp:
        raise RuntimeError(
            f"{record_path} tokenFingerprint mismatch: expected {expected_fp!r}, got {record.get('tokenFingerprint')!r}"
        )


def running_windows(binary: PurePath) -> dict[int, str]:
    """Match the image path even if access to its command line is denied."""
    found = {}
    if psutil is None:
        query = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-CimInstance Win32_Process | "
                 "Where-Object { $_.ExecutablePath -eq $env:SMOKE_BINARY } | "
                 "ForEach-Object { \"$($_.ProcessId) $($_.CommandLine)\" }")
        out = subprocess.run(["powershell", "-NoProfile", "-Command", query], capture_output=True, encoding="utf-8",
                             errors="replace", check=True, timeout=30, env={**os.environ, "SMOKE_BINARY": str(binary)}).stdout
        for line in out.splitlines():
            if line.strip():
                pid, _, command = line.strip().partition(" ")
                found[int(pid)] = (command or str(binary))[:300]
        return found

    target = ntpath.normcase(ntpath.normpath(binary))
    for process in psutil.process_iter(["pid", "exe"]):
        try:
            info = process.info
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            continue
        exe = info["exe"]
        if not exe or ntpath.normcase(ntpath.normpath(exe)) != target:
            continue
        # Reading a command line is expensive on Windows. Even a process
        # that exits before this diagnostic read counts toward the limit.
        try:
            command = process.cmdline()
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            command = None
        found[info["pid"]] = " ".join(command or [exe])[:300]
    return found


def running(binary: Path) -> dict[int, str]:
    """``{pid: command line}`` of the processes running *binary*."""
    if os.name == "nt":
        return running_windows(binary)
    out = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, encoding="utf-8",
                         errors="replace", check=True).stdout
    rows = [line.strip() for line in out.splitlines() if line.split(None, 1)[1:2]
            and line.split(None, 1)[1].startswith(str(binary))]
    return {int(row.split(None, 1)[0]): row.split(None, 1)[1][:300] for row in rows}


def main() -> int:
    binary = Path(sys.argv[1]).resolve()
    if before := running(binary):
        print(f"already running before the check: {before}")
        return 1
    seen: dict[int, str] = {}

    def watch(seconds: float) -> dict[int, str]:
        """Everything seen during *seconds*; cuts the chain and fails once too many processes appeared."""
        found: dict[int, str] = {}
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            now = running(binary)
            found.update(now)
            seen.update(now)
            if len(seen) > LIMIT:
                binary.rename(binary.with_name(binary.name + ".runaway"))
                raise SystemExit(f"runaway: {len(seen)} processes, e.g. {list(seen.values())[-3:]}")
            time.sleep(0.2)
        return found

    home = os.path.realpath(tempfile.mkdtemp(prefix="hermes-respawn-smoke-"))
    lock_dir = os.path.join(home, "gateway-locks")
    env = {
        **os.environ,
        "HERMES_HOME": os.path.join(home, ".hermes"),
        "HERMES_GATEWAY_LOCK_DIR": lock_dir,
        "PYTHONUTF8": "1",
    }
    env.pop("HERMES_DESKTOP", None)
    env.pop("HERMES_DASHBOARD_SESSION_TOKEN", None)
    # Since v1.0 the dashboard auto-starts a session owner (``gateway run --sessions-only --idle-exit``) that leaves
    # on its own once no client uses it, after ``gateway.unmanaged_idle_exit_seconds`` (600 by default). A short
    # window keeps the rule this check enforces: every process this binary starts must exit by itself in time.
    os.makedirs(env["HERMES_HOME"])
    Path(env["HERMES_HOME"], "config.yaml").write_text(
        f"gateway:\n  unmanaged_idle_exit_seconds: {IDLE_EXIT}\n", encoding="utf-8")
    commands = [
        (["sessions", "list"], 0),
        (["plugins", "list"], 0),
        (["-I", "-c", "import hermes_bootstrap; print(1)"], 2),
        (["-m", "hermes_cli.default_plugins"], 2),
        ([str(Path(__file__).resolve())], 2),
    ]
    for args, expected in commands:
        done = subprocess.run([str(binary), *args], env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              encoding="utf-8", errors="replace", timeout=180, check=False)
        watch(1)
        if done.returncode != expected:
            print(f"{args}: exit {done.returncode}, expected {expected}\n{done.stdout[-1500:]}\n{done.stderr[-1500:]}")
            return 1
        print(f"{args[:2]}: exit {done.returncode}")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with open(os.path.join(home, "dashboard.log"), "wb") as log:
        dashboard = subprocess.Popen([str(binary), "dashboard", "--no-open", "--port", str(port)], env=env,
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    try:
        deadline = time.monotonic() + 120
        while True:
            watch(1)
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as reply:
                    reply.read()
                break
            except OSError as exc:
                if dashboard.poll() is not None or time.monotonic() > deadline:
                    print(f"the dashboard did not come up: {exc}\n{Path(log.name).read_text('utf-8', 'replace')[-3000:]}")
                    return 1
        verify_dashboard_rendezvous(Path(lock_dir), port=port, pid=dashboard.pid)
        watch(10)
    finally:
        dashboard.terminate()
        dashboard.wait(60)
    print("dashboard: started and stopped")
    watch(SETTLE)
    if left := watch(WATCH):
        print(f"processes of the runtime were still appearing {SETTLE}s after the last command exited: {left}")
        return 1
    print(f"No leftover runtime process for {WATCH}s ({len(seen)} helpers seen before that)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
