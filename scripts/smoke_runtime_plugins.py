"""Import every bundled plugin with the packaged runtime (FORK_NOTES P-092).

cn.25 reached Windows users with ten bundled plugins that failed on every
launch (the weixin/qqbot/signal/whatsapp_cloud/bluebubbles platforms,
session-token, the default delegation provider, web-perplexity, lmstudio and
solstice). A failed bundled platform plugin also shadows the built-in adapter
of the same name, so those channels stopped working. Nothing in the release
pipeline imported the plugin tree the frozen runtime actually loads.

This smoke walks the bundled plugins root, imports each plugin directory
under the module name the runtime's own loader gives it, inside the frozen
process, and exits non-zero on any failure.

Usage::

    HERMES_HOME=<scratch dir> <runtime> __run-script scripts/smoke_runtime_plugins.py

Environment:

``HERMES_SMOKE_PLUGINS_DIR``
    Plugin tree to check. Defaults to the runtime's bundled plugins directory
    (``HERMES_BUNDLED_PLUGINS`` or ``<_internal>/plugins``).
``HERMES_SMOKE_PLUGINS_SOURCE``
    Optional source ``plugins/`` tree. The checked tree must then carry the
    same plugin manifests: an extra one is a leftover from another build, a
    missing one was dropped by packaging.
``HERMES_SMOKE_PLUGINS_REPORT``
    Optional path for a JSON report.
``HERMES_SMOKE_ALLOW_SOURCE=1``
    Allow running from a source checkout (tests). Release gates run frozen.
"""

import importlib.util
import ipaddress
import json
import os
import socket
import sys
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from pathlib import Path
from unittest.mock import patch

MANIFEST_NAMES = ("plugin.yaml", "plugin.yml", "plugin.json")
SKIP_DIRS = {"__pycache__", "node_modules", ".git"}
# Categories with their own discovery code; PluginManager skips them
# (hermes_cli.plugins.PluginManager._collect_directory_manifests).
MODULE_PREFIX = {
    "model-providers": "plugins.model_providers",
    "memory": "plugins.memory",
    "context_engine": "plugins.context_engine",
    "config_backends": "plugins.config_backends",
}


@dataclass
class Result:
    plugin: str
    loader: str
    status: str = "ok"  # ok | failed | skipped
    detail: str = ""


def manifest_dirs(root: Path) -> list[Path]:
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS)
        if any(name in filenames for name in MANIFEST_NAMES):
            found.append(Path(dirpath))
    return sorted(found)


def _relative(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _evict(module_name: str) -> None:
    prefix = module_name + "."
    for name in [n for n in sys.modules if n == module_name or n.startswith(prefix)]:
        del sys.modules[name]


def _exec_package(module_name: str, plugin_dir: Path):
    """Import *plugin_dir* as *module_name*, the way the category loaders do."""
    init_file = plugin_dir / "__init__.py"
    if not init_file.is_file():
        raise FileNotFoundError(f"no __init__.py in {plugin_dir}")
    _evict(module_name)
    spec = importlib.util.spec_from_file_location(
        module_name, init_file, submodule_search_locations=[str(plugin_dir)]
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot create a module spec for {init_file}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        _evict(module_name)
        raise
    return module


def _error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _is_loopback(address) -> bool:
    host = address[0] if isinstance(address, tuple) and address else address
    if not isinstance(host, str):
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _block_network(stack: ExitStack) -> None:
    """Refuse outbound connects; loopback stays open for socketpair()."""
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def connect(sock, address):
        if not _is_loopback(address):
            raise RuntimeError("network access is disabled during the plugin smoke")
        return real_connect(sock, address)

    def connect_ex(sock, address):
        if not _is_loopback(address):
            raise RuntimeError("network access is disabled during the plugin smoke")
        return real_connect_ex(sock, address)

    stack.enter_context(patch.object(socket.socket, "connect", connect))
    stack.enter_context(patch.object(socket.socket, "connect_ex", connect_ex))


def check_inventory(root: Path, source: Path, found: list[Path]) -> list[Result]:
    actual = {_relative(root, path) for path in found}
    expected = {_relative(source, path) for path in manifest_dirs(source)}
    results = [
        Result(
            name,
            "inventory",
            "failed",
            "not in the source tree (left over from another build)",
        )
        for name in sorted(actual - expected)
    ]
    results += [
        Result(name, "inventory", "failed", "missing from the packaged tree")
        for name in sorted(expected - actual)
    ]
    return results


def check_plugins(root: Path, found: list[Path]) -> list[Result]:
    from hermes_cli.plugins import PluginManager

    manager = PluginManager()
    manifests = manager._scan_directory(
        root, source="bundled", skip_names=set(MODULE_PREFIX) | {"platforms"}
    )
    manifests += manager._scan_directory(root / "platforms", source="bundled")
    discovered = {Path(m.path).resolve(): m for m in manifests if m.path}

    results = []
    for plugin_dir in found:
        name = _relative(root, plugin_dir)
        category = name.split("/", 1)[0]
        prefix = MODULE_PREFIX.get(category)
        if prefix is not None:
            loader = category
            module_name = f"{prefix}.{plugin_dir.name.replace('-', '_')}"
            if plugin_dir.parent != root / category:
                results.append(
                    Result(name, loader, "skipped", "not discovered by the runtime")
                )
                continue
            try:
                _exec_package(module_name, plugin_dir)
            except (Exception, SystemExit) as exc:
                results.append(Result(name, loader, "failed", _error(exc)))
            else:
                results.append(Result(name, loader))
            continue

        loader = "plugin-manager"
        manifest = discovered.get(plugin_dir.resolve())
        if manifest is None:
            results.append(
                Result(name, loader, "skipped", "not discovered by the runtime")
            )
            continue
        if manifest.portable:
            results.append(
                Result(name, loader, "skipped", "portable package, no Python module")
            )
            continue
        try:
            module = manager._load_directory_module(
                manifest, module_name=manager._policy_module_name(manifest)
            )
        except (Exception, SystemExit) as exc:
            results.append(Result(name, loader, "failed", _error(exc)))
            continue
        if not callable(getattr(module, "register", None)):
            results.append(Result(name, loader, "failed", "no register() function"))
        else:
            results.append(Result(name, loader, detail=manifest.name or ""))
    return results


def main() -> int:
    if (
        not getattr(sys, "frozen", False)
        and os.environ.get("HERMES_SMOKE_ALLOW_SOURCE") != "1"
    ):
        print("Run this smoke with the frozen runtime (__run-script)", file=sys.stderr)
        return 2
    if not os.environ.get("HERMES_HOME"):
        print(
            "Set HERMES_HOME to a scratch directory before running the smoke",
            file=sys.stderr,
        )
        return 2
    os.environ.setdefault("HERMES_ENABLE_PROJECT_PLUGINS", "0")

    from hermes_cli.plugins import get_bundled_plugins_dir

    override = os.environ.get("HERMES_SMOKE_PLUGINS_DIR")
    root = Path(override) if override else get_bundled_plugins_dir()
    root = root.resolve()
    if not root.is_dir():
        print(f"Bundled plugins directory is missing: {root}", file=sys.stderr)
        return 1
    found = manifest_dirs(root)
    if not found:
        print(f"No plugin manifests under {root}", file=sys.stderr)
        return 1

    results: list[Result] = []
    source = os.environ.get("HERMES_SMOKE_PLUGINS_SOURCE")
    if source:
        results += check_inventory(root, Path(source).resolve(), found)
    with ExitStack() as stack:
        _block_network(stack)
        results += check_plugins(root, found)

    for result in results:
        line = f"{result.status.upper():7} {result.loader:15} {result.plugin}"
        print(f"{line}  {result.detail}" if result.detail else line)
    counts = {
        status: sum(r.status == status for r in results)
        for status in ("ok", "skipped", "failed")
    }
    print(
        f"Bundled plugin smoke: {counts['ok']} imported, {counts['skipped']} skipped, "
        f"{counts['failed']} failed ({len(found)} manifests under {root})"
    )

    report = os.environ.get("HERMES_SMOKE_PLUGINS_REPORT")
    if report:
        Path(report).parent.mkdir(parents=True, exist_ok=True)
        Path(report).write_text(
            json.dumps(
                {
                    "root": str(root),
                    "frozen": bool(getattr(sys, "frozen", False)),
                    "counts": counts,
                    "results": [asdict(r) for r in results],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
