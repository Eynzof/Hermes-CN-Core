"""[spike] 方案 C 原型：测量一个 native payload。不合入正式分支。

量：目录大小和构成、zip 体积、解压耗时、启动耗时、dashboard 到就绪耗时、插件安装。
只用标准库，用构建机上的引导 Python 跑；被测的是 payload 自己的启动器。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

WIN = os.name == "nt"


def tree_stats(root: Path) -> dict:
    total = files = pyc = links = 0
    top: dict[str, int] = {}
    for directory, dirs, names in os.walk(root):
        for name in names:
            path = Path(directory) / name
            if path.is_symlink():
                links += 1
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            total += size
            files += 1
            if name.endswith(".pyc"):
                pyc += size
            parts = path.relative_to(root).parts
            key = "/".join(parts[:2]) if parts[0] == "tools" and len(parts) > 2 else parts[0]
            top[key] = top.get(key, 0) + size
    mb = lambda n: round(n / 1048576, 1)
    return {"mb": mb(total), "files": files, "symlinks": links, "pyc_mb": mb(pyc),
            "top": {k: mb(v) for k, v in sorted(top.items(), key=lambda kv: -kv[1])[:16]}}


def isolated_env(home: Path, extra: dict | None = None) -> dict:
    home.mkdir(parents=True, exist_ok=True)
    env = {"HOME": str(home), "USERPROFILE": str(home), "HERMES_HOME": str(home / ".hermes"),
           "PYTHONUTF8": "1", "LANG": "en_US.UTF-8"}
    if WIN:
        for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "SYSTEMDRIVE", "NUMBER_OF_PROCESSORS",
                    "PROCESSOR_ARCHITECTURE", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES"):
            for name, value in os.environ.items():
                if name.upper() == key:
                    env[name] = value
        root = os.environ.get("SystemRoot", r"C:\Windows")
        env["PATH"] = os.pathsep.join([rf"{root}\System32", root, rf"{root}\System32\WindowsPowerShell\v1.0"])
        env["APPDATA"] = str(home / "AppData" / "Roaming")
        env["LOCALAPPDATA"] = str(home / "AppData" / "Local")
        env["TEMP"] = env["TMP"] = str(home / "tmp")
        (home / "tmp").mkdir(exist_ok=True)
    else:
        env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
    for key in ("HTTPS_PROXY", "HTTP_PROXY", "UV_INDEX_URL", "NO_PROXY"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    env.update(extra or {})
    return env


def timed(command: list[str], env: dict, timeout: int = 900) -> dict:
    started = time.perf_counter()
    try:
        done = subprocess.run(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=timeout)
        rc, output = done.returncode, done.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as exc:
        rc, output = "timeout", (exc.stdout or b"").decode("utf-8", "replace")
    return {"secs": round(time.perf_counter() - started, 2), "rc": rc, "tail": output[-1500:]}


def kill_tree(process: subprocess.Popen) -> None:
    if WIN:
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
    else:
        process.terminate()
    try:
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        process.kill()


def hermes_exe(payload: Path) -> Path:
    manifest = payload / "manifest.json"
    if manifest.is_file():
        return payload / json.loads(manifest.read_text("utf-8"))["runtime"]["commands"]["hermes"]
    found = [p for p in payload.glob("hermes-agent-cn-runtime-*") if p.is_file()]
    if not found:
        raise FileNotFoundError(f"no launcher in {payload}")
    return found[0]


def port_open(port: int) -> bool:
    import socket
    with socket.socket() as probe:
        probe.settimeout(0.2)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def dashboard_ready(exe: Path, home: Path, port: int) -> dict:
    ready = home / "ready-file"
    ready.unlink(missing_ok=True)
    env = isolated_env(home, {"HERMES_DESKTOP": "1", "HERMES_DESKTOP_MANAGED": "1", "HERMES_GATEWAY_DETACHED": "1",
                              "HERMES_DISABLE_LAZY_INSTALLS": "1", "HERMES_DESKTOP_READY_FILE": str(ready)})
    log = (home / f"dashboard-{port}.log").open("wb")
    started = time.perf_counter()
    process = subprocess.Popen([str(exe), "dashboard", "--host", "127.0.0.1", "--port", str(port), "--no-open"],
                               env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    ok = False
    port_secs = None
    while time.perf_counter() - started < 120:
        if port_secs is None and port_open(port):
            port_secs = round(time.perf_counter() - started, 2)
        if ready.is_file() and ready.stat().st_size:
            ok = True
            break
        if port_secs is not None and time.perf_counter() - started > port_secs + 5:
            break  # 这个版本不写就绪文件，以端口为准
        if process.poll() is not None:
            break
        time.sleep(0.05)
    secs = round(time.perf_counter() - started, 2)
    kill_tree(process)
    log.close()
    time.sleep(1.5)
    tail = (home / f"dashboard-{port}.log").read_text("utf-8", "replace")[-600:]
    return {"secs": secs if ok else port_secs, "port_secs": port_secs, "ready": ok,
            **({} if ok or port_secs is not None else {"tail": tail})}


def startup(payload: Path, scratch: Path, label: str, port: int) -> dict:
    exe = hermes_exe(payload)
    home = scratch / f"home-{label}"
    env = isolated_env(home, {"HERMES_DISABLE_LAZY_INSTALLS": "1"})
    result = {"version": [], "tools_list": [], "dashboard": []}
    for _ in range(5):
        run = timed([str(exe), "--version"], env, 300)
        result["version"].append([run["secs"], run["rc"]])
        if run["rc"] != 0:
            result["version_tail"] = run["tail"]
    for _ in range(3):
        run = timed([str(exe), "tools", "list"], env, 300)
        result["tools_list"].append([run["secs"], run["rc"]])
        if run["rc"] != 0:
            result["tools_tail"] = run["tail"]
    for index in range(3):
        result["dashboard"].append(dashboard_ready(exe, home, port + index))
    result["user_pyc_files"] = sum(1 for _ in home.rglob("*.pyc"))
    return result


def dist_names(site: Path) -> set[str]:
    return {entry.name.split("-")[0].lower() for entry in site.iterdir() if entry.name.endswith(".dist-info")}


def plugins(payload: Path, scratch: Path, names: list[str]) -> dict:
    manifest = json.loads((payload / "manifest.json").read_text("utf-8"))
    exe = hermes_exe(payload)
    home = scratch / "home-plugins"
    env = isolated_env(home)
    result: dict = {"installs": {}}
    for name in names:
        run = timed([str(exe), "plugins", "install", name, "--enable", "--yes-deps"], env, 1500)
        enabled = "enabled" in run["tail"] and "refused" not in run["tail"]
        result["installs"][name] = {"secs": run["secs"], "rc": run["rc"], "enabled": enabled,
                                    "home_mb": tree_stats(home)["mb"], "tail": run["tail"][-700:]}
    venvs = [p for p in home.rglob("venv") if p.is_dir() and p.parent.parent.name == "environments"]
    result["generations"] = [str(p.relative_to(home)) for p in venvs]
    if venvs:
        sites = list(venvs[-1].glob("lib/python*/site-packages")) + list(venvs[-1].glob("Lib/site-packages"))
        base = dist_names(payload / manifest["runtime"]["sitePackages"])
        new = dist_names(sites[0]) if sites else set()
        result["generation_mb"] = tree_stats(venvs[-1])["mb"]
        result["dists"] = {"payload": len(base), "generation": len(new),
                           "missing": sorted(base - new), "added": sorted(new - base)}
    result["home_top"] = tree_stats(home)["top"]
    result["tools_list_after"] = []
    for _ in range(3):
        after = timed([str(exe), "tools", "list"], env, 300)
        result["tools_list_after"].append([after["secs"], after["rc"]])
    result["dashboard_after"] = [dashboard_ready(exe, home, 19471 + index) for index in range(2)]
    return result


def seven_zip() -> str | None:
    return shutil.which("7z") or shutil.which("7zz")


def archive(payload: Path, scratch: Path) -> dict:
    tool = seven_zip()
    target = scratch / "payload.zip"
    started = time.perf_counter()
    if tool:
        subprocess.run([tool, "a", "-tzip", "-mx=5", "-bso0", "-bsp0", str(target), str(payload)], check=True)
    elif shutil.which("zip"):
        tool = "zip"
        subprocess.run(["zip", "-qry", str(target), payload.name], cwd=payload.parent, check=True)
    else:
        shutil.make_archive(str(target.with_suffix("")), "zip", payload.parent, payload.name)
    return {"zip_mb": round(target.stat().st_size / 1048576, 1), "zip_secs": round(time.perf_counter() - started, 1),
            "tool": tool or "shutil"}


def extract(scratch: Path, label: str) -> tuple[Path, float]:
    tool = seven_zip()
    out = scratch / f"x-{label}"
    started = time.perf_counter()
    if tool:
        subprocess.run([tool, "x", "-bso0", "-bsp0", f"-o{out}", str(scratch / "payload.zip")], check=True)
    elif shutil.which("unzip"):
        subprocess.run(["unzip", "-q", str(scratch / "payload.zip"), "-d", str(out)], check=True)
    else:
        shutil.unpack_archive(scratch / "payload.zip", out)
    return out, round(time.perf_counter() - started, 1)


def powershell(script: str) -> str:
    done = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True)
    return (done.stdout + done.stderr).strip()


def defender(set_realtime: bool | None = None) -> dict:
    if not WIN:
        return {}
    result: dict = {}
    if set_realtime:
        # 托管 runner 的镜像给整个盘加了排除项；不清掉的话开了实时防护也不扫。
        result["set"] = powershell(
            "$p = Get-MpPreference; "
            "foreach ($x in @($p.ExclusionPath)) { if ($x) { Remove-MpPreference -ExclusionPath $x } }; "
            "foreach ($x in @($p.ExclusionProcess)) { if ($x) { Remove-MpPreference -ExclusionProcess $x } }; "
            "foreach ($x in @($p.ExclusionExtension)) { if ($x) { Remove-MpPreference -ExclusionExtension $x } }; "
            "Set-MpPreference -DisableRealtimeMonitoring $false -DisableBehaviorMonitoring $false "
            "-DisableIOAVProtection $false -DisableScriptScanning $false")[-300:]
        time.sleep(10)
    try:
        result["status"] = json.loads(powershell(
            "Get-MpComputerStatus | Select-Object AntivirusEnabled,RealTimeProtectionEnabled,"
            "BehaviorMonitorEnabled,IoavProtectionEnabled,OnAccessProtectionEnabled | ConvertTo-Json -Compress"))
        result["exclusions"] = json.loads(powershell(
            "Get-MpPreference | Select-Object ExclusionPath,ExclusionProcess,ExclusionExtension | ConvertTo-Json -Compress"))
    except ValueError as exc:
        result["error"] = str(exc)[:200]
    return result


def main() -> int:
    payload = Path(sys.argv[1]).resolve()
    report_path = Path(sys.argv[2]).resolve()
    names = sys.argv[3].split(",") if len(sys.argv) > 3 and sys.argv[3] else []
    scratch = Path(tempfile.mkdtemp(prefix="pc-", dir=os.environ.get("SPIKE_SCRATCH") or None))
    report: dict = {"payload": str(payload), "platform": sys.platform, "cpus": os.cpu_count()}
    def phase(name, fn):
        started = time.perf_counter()
        try:
            report[name] = fn()
        except Exception as exc:  # 一个阶段失败不丢掉其余数据
            report[name] = {"error": f"{type(exc).__name__}: {exc}"[:600]}
        print(f"[{name}] {time.perf_counter() - started:.1f}s", flush=True)
        report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    phase("size", lambda: tree_stats(payload))
    phase("defender_initial", defender)
    phase("startup_built", lambda: startup(payload, scratch, "built", 19441))
    phase("archive", lambda: archive(payload, scratch))

    def extracted_startup(label: str, port: int) -> dict:
        out, secs = extract(scratch, label)
        return {"extract_secs": secs, **startup(out / payload.name, scratch, label, port)}

    phase("extracted", lambda: extracted_startup("a", 19451))
    if WIN and os.environ.get("SPIKE_DEFENDER_ON") != "0":
        phase("defender_on", lambda: defender(set_realtime=True))
        phase("extracted_defender_on", lambda: extracted_startup("b", 19461))
    if names and (payload / "manifest.json").is_file():
        phase("plugins", lambda: plugins(payload, scratch, names))
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    shutil.rmtree(scratch, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
