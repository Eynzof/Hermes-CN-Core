"""Regression tests for the signed desktop runtime release workflow.

The desktop runtime is a frozen PyInstaller executable, so it CANNOT
lazy-install dependencies at first use (no working pip inside the binary).
Default desktop backends must therefore be bundled via the
``cn-desktop`` aggregate extra and collected by PyInstaller. These tests pin
that contract and the optional Hindsight wheel installation so a backend can't silently drop out of the build again — the
failure mode behind issue #16 (MCP) and the 飞书/钉钉/企微/微信 desktop reports.
"""

import hashlib
from itertools import pairwise
import json
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import hermes_yaml as yaml
from packaging.specifiers import SpecifierSet
from packaging.version import Version

import tomllib


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _workflow_text() -> str:
    workflow = _repo_root() / ".github" / "workflows" / "release-runtime.yml"
    return workflow.read_text(encoding="utf-8", errors="replace")


def _workflow_step_script(job: str, name: str) -> str:
    workflow = yaml.safe_load(_workflow_text())
    return next(step["run"] for step in workflow["jobs"][job]["steps"] if step.get("name") == name)


@pytest.mark.skipif(shutil.which("bash") is None, reason="workflow steps run in bash")
def test_runtime_dispatch_requires_signing_and_pins_artifact_tag(tmp_path):
    output = tmp_path / "outputs"
    env = {
        **os.environ,
        "GITHUB_OUTPUT": str(output),
        "INPUT_VERSION": "0.21.0-cn.14",
        "INPUT_CHANNEL": "stable",
        "INPUT_ARTIFACT_TAG": "",
        "RUNTIME_ARTIFACT_BASE_URL": "https://downloads.example.test",
        "RUNTIME_SIGN_PRIVATE_KEY_PEM": "",
    }
    script = _workflow_step_script("build", "Resolve runtime version + channel")
    command = ["bash", "-e", "-o", "pipefail", "-c", script]
    # This check happens before setup/build tooling; no unsigned candidate can
    # get through just because a fork or environment omitted its secret.
    result = subprocess.run(command, cwd=_repo_root(), env=env, capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "RUNTIME_SIGN_PRIVATE_KEY_PEM is required" in result.stdout
    assert not output.exists()

    env["RUNTIME_SIGN_PRIVATE_KEY_PEM"] = "preflight-presence-only"
    (tmp_path / "pyproject.toml").write_text('version = "0.21.0"\n', encoding="utf-8")
    # [CN-fork] P-067: the step records ``git rev-parse HEAD`` as the source commit (recovery builds
    # compare it), so the stand-in checkout must be a repository with a commit.
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "stand-in"], cwd=tmp_path, check=True)
    env["RECOVERY_SHA"] = ""
    result = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "artifact_tag=runtime-v0.21.0-cn.14\n" in output.read_text(encoding="utf-8")

    env["GITHUB_REF_TYPE"] = "branch"
    env["RECOVERY_SHA"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, check=True)
    env["RECOVERY_SHA"] = "0" * 40
    rejected = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, check=False)
    assert rejected.returncode != 0 and "Recovery requires the existing stable runtime tag" in rejected.stdout

    env["RECOVERY_SHA"] = ""
    env["RUNTIME_ARTIFACT_BASE_URL"] = "http://downloads.example.test"
    result = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "must use HTTPS" in result.stdout


@pytest.mark.skipif(shutil.which("bash") is None, reason="workflow steps run in bash")
@pytest.mark.parametrize("damage", [None, "missing-platform", "changed-archive", "mixed-source"])
def test_runtime_release_rejects_incomplete_or_changed_archives(tmp_path, damage):
    for platform, arch in (("win32", "x64"), ("darwin", "arm64"), ("darwin", "x64"), ("linux", "x64")):
        directory = tmp_path / "dist" / f"runtime-{platform}-{arch}"
        directory.mkdir(parents=True)
        contents = f"candidate:{platform}/{arch}".encode()
        archive = directory / f"hermes-agent-cn-runtime-{platform}-{arch}.zip"
        archive.write_bytes(contents)
        manifest = {
            "schemaVersion": 2, "signature": "signed-by-earlier-step",
            "platform": platform, "arch": arch, "runtimeVersion": "0.21.0-cn.14",
            "channel": "stable", "sourceCommit": "same-source",
            "sha256": hashlib.sha256(contents).hexdigest(),
        }
        if platform == "win32":
            if damage == "missing-platform":
                continue
            if damage == "changed-archive":
                archive.write_bytes(b"changed-after-signing")
            if damage == "mixed-source":
                manifest["sourceCommit"] = "another-source"
        (directory / f"stable-{platform}-{arch}.json").write_text(json.dumps(manifest), encoding="utf-8")

    script = _workflow_step_script("release", "Verify complete signed release set")
    # Reuse this test's interpreter instead of whichever python3 happens to be
    # first on the host PATH (the CI image has Python >= 3.11).
    script = script.replace("python3 -", f"{shlex.quote(sys.executable)} -", 1)
    # [CN-fork] P-067: the step reads the recovery inputs (empty for a normal release).
    env = {**os.environ, "RECOVERY_SHA": "", "RECOVERY_VERSION": ""}
    result = subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True,
                            check=False)
    assert (result.returncode == 0) == (damage is None), result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("bash") is None, reason="workflow steps run in bash")
@pytest.mark.parametrize("exit_code,message,accepted", [
    (1, "cua-driver: not installed", True),
    (1, "ModuleNotFoundError: computer_use", False),
    (2, "cua-driver: not installed", False),
])
def test_runtime_smoke_only_accepts_expected_missing_driver(tmp_path, exit_code, message, accepted):
    binary = tmp_path / "dist/hermes-agent-cn-runtime-linux-x64/hermes-agent-cn-runtime-linux-x64"
    binary.parent.mkdir(parents=True)
    binary.write_text(
        '#!/usr/bin/env bash\nif [[ "$1" == computer-use ]]; then\n'
        f"printf '%s\\n' {shlex.quote(message)}\nexit {exit_code}\nfi\n",
        encoding="utf-8",
    )
    binary.chmod(0o755)
    script = _workflow_step_script("build", "Smoke-test the binary")
    for key, value in (("platform", "linux"), ("arch", "x64"), ("ext", "")):
        script = script.replace("${{ matrix." + key + " }}", value)
    result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert (result.returncode == 0) == accepted, result.stdout + result.stderr


_PLUGIN_GATE = "Verify every bundled plugin imports in the frozen runtime"


def _write_plugin(root: Path, relative: str, body: str = "def register(ctx):\n    pass\n", kind: str = "") -> None:
    plugin = root / relative
    plugin.mkdir(parents=True)
    manifest = f"name: {plugin.name}-plugin\nversion: 1.0.0\n" + (f"kind: {kind}\n" if kind else "")
    (plugin / "plugin.yaml").write_text(manifest, encoding="utf-8")
    (plugin / "__init__.py").write_text(body, encoding="utf-8")


def _plugin_tree(root: Path) -> Path:
    root.mkdir(parents=True)
    (root / "__init__.py").write_text("", encoding="utf-8")
    _write_plugin(root, "standalone")
    _write_plugin(root, "web/searchy")
    _write_plugin(root, "platforms/chatty", kind="platform")
    _write_plugin(root, "model-providers/acme", body="PROFILE = 'acme'\n")
    _write_plugin(root, "memory/notes")
    return root


@pytest.mark.skipif(shutil.which("bash") is None, reason="workflow steps run in bash")
@pytest.mark.parametrize("damage,culprit", [
    (None, None),
    # P-092: what cn.25 shipped on Windows — plugins of an older build that
    # import modules this runtime does not have, and a leftover that imports.
    ("broken-platform", "platforms/chatty"),
    ("broken-provider", "model-providers/acme"),
    ("stale-plugin", "web/perplexity"),
    ("dropped-plugin", "web/searchy"),
])
def test_release_gate_imports_every_bundled_plugin(tmp_path, damage, culprit):
    name = "hermes-agent-cn-runtime-linux-x64"
    source = _plugin_tree(tmp_path / "plugins")
    if damage == "broken-platform":
        (source / "platforms/chatty/__init__.py").write_text(
            "from gateway.platforms._shared import cancel_task\n", encoding="utf-8"
        )
    if damage == "broken-provider":
        # [CN-fork] v0.23.6 added ``agent.reasoning_effort.generic_nested_reasoning``; import a name
        # no release has, so the provider still fails to import.
        (source / "model-providers/acme/__init__.py").write_text(
            "from agent.reasoning_effort import cn_removed_reasoning_helper\n", encoding="utf-8"
        )
    payload = tmp_path / "dist" / name / "_internal" / "plugins"
    shutil.copytree(source, payload)
    if damage == "stale-plugin":
        _write_plugin(payload, "web/perplexity")
    if damage == "dropped-plugin":
        shutil.rmtree(payload / "web" / "searchy")

    (tmp_path / "scripts").mkdir()
    shutil.copy2(_repo_root() / "scripts" / "smoke_runtime_plugins.py", tmp_path / "scripts")
    # Stand-in for the frozen runtime's hidden ``__run-script`` command.
    binary = tmp_path / "dist" / name / name
    binary.write_text(
        '#!/usr/bin/env bash\n[[ "$1" == __run-script ]] || exit 64\n'
        f"export PYTHONPATH={shlex.quote(str(_repo_root()))} HERMES_SMOKE_ALLOW_SOURCE=1\n"
        f'exec {shlex.quote(sys.executable)} "$2"\n',
        encoding="utf-8",
    )
    binary.chmod(0o755)

    script = _workflow_step_script("build", _PLUGIN_GATE)
    for key, value in (("platform", "linux"), ("arch", "x64"), ("ext", "")):
        script = script.replace("${{ matrix." + key + " }}", value)
    env = {**os.environ, "RUNNER_TEMP": str(tmp_path / "runner-temp")}
    env.pop("HERMES_BUNDLED_PLUGINS", None)
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True, check=False
    )
    output = result.stdout + result.stderr
    if culprit is None:
        assert result.returncode == 0, output
        assert "5 imported, 0 skipped, 0 failed" in output
    else:
        assert result.returncode != 0, output
        assert any(line.startswith("FAILED") and culprit in line for line in output.splitlines()), output


def test_release_gate_checks_the_signed_payload_before_upload():
    steps = [step.get("name") for step in yaml.safe_load(_workflow_text())["jobs"]["build"]["steps"]]
    gate = steps.index(_PLUGIN_GATE)
    assert steps.index("Sign macOS runtime payload") < gate < steps.index("Zip artifact")
    script = _workflow_step_script("build", _PLUGIN_GATE)
    assert 'HERMES_SMOKE_PLUGINS_DIR="dist/$NAME/_internal/plugins"' in script
    assert "HERMES_SMOKE_PLUGINS_SOURCE=plugins" in script
    assert "|| true" not in script and "continue-on-error" not in _workflow_text()


def test_plugin_smoke_refuses_a_source_run_or_the_user_home(tmp_path):
    script = _repo_root() / "scripts" / "smoke_runtime_plugins.py"
    env = {key: value for key, value in os.environ.items() if not key.startswith("HERMES_SMOKE_")}
    env["PYTHONPATH"] = str(_repo_root())
    env["HERMES_HOME"] = str(tmp_path)
    result = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 2 and "frozen runtime" in result.stderr
    env["HERMES_SMOKE_ALLOW_SOURCE"] = "1"
    env.pop("HERMES_HOME")
    result = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 2 and "HERMES_HOME" in result.stderr


def _cn_desktop_extra() -> list[str]:
    if tomllib is None:  # pragma: no cover
        pytest.skip("tomllib unavailable")
    data = tomllib.loads((_repo_root() / "pyproject.toml").read_text(encoding="utf-8", errors="replace"))
    return data["project"]["optional-dependencies"]["cn-desktop"]


def _frozen_verify_packages() -> set[str]:
    """The package names whose dist-info the workflow asserts in the frozen output.

    Parses the ``for pkg in ... ; do`` loop in the "Verify frozen runtime
    backends" step (continuation backslashes stripped) into a set of names.
    """
    text = _workflow_text()
    start = text.index("for pkg in ") + len("for pkg in ")
    body = text[start : text.index("; do", start)]
    return set(body.replace("\\", "").split())


def test_runtime_workflow_installs_cn_desktop_extra_from_lock():
    """The frozen runtime installs the locked cn-desktop aggregate extra.

    cn-desktop is the single source of truth for "what the desktop ships".
    Bare pip resolution is forbidden because it ignores ``[tool.uv]``
    overrides and can silently select a different transitive dependency set.
    """
    workflow = _workflow_text()
    sync_commands = [
        shlex.split(line.strip())
        for line in workflow.splitlines()
        if line.strip().startswith("uv sync ")
    ]

    assert any(
        "--locked" in command
        and any(
            command[index : index + 2] == ["--extra", "cn-desktop"]
            for index in range(len(command) - 1)
        )
        for command in sync_commands
    ), "release-runtime.yml must install the locked cn-desktop extra with uv"
    assert 'pip install -e ".[cn-desktop]"' not in workflow


def test_runtime_workflow_python_satisfies_project_requirement():
    """The release builder must run a Python accepted by pyproject.toml.

    [CN-fork] D-0039: the builder uses the interpreter pm/lock.json pins (``setup-pm`` with
    ``toolchain: all``, which adds the pinned Node and pnpm) instead of actions/setup-python."""
    if tomllib is None:  # pragma: no cover
        pytest.skip("tomllib unavailable")

    project = tomllib.loads(
        (_repo_root() / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
    )["project"]
    workflow = _workflow_text()
    assert "uses: ./.github/actions/setup-pm" in workflow and "toolchain: all" in workflow, (
        "release-runtime.yml must set up the locked PM Python"
    )
    lock = json.loads((_repo_root() / "pm" / "lock.json").read_text(encoding="utf-8"))
    pinned = next(v["version"] for k, v in _walk_items(lock) if k == "python" and isinstance(v, dict) and "version" in v)
    workflow_python = Version(pinned.split("+", 1)[0])
    requires_python = SpecifierSet(project["requires-python"])
    assert workflow_python in requires_python, (
        f"release-runtime.yml uses Python {workflow_python}, which does not "
        f"satisfy pyproject.toml requires-python {requires_python}"
    )


def _walk_items(node):
    if isinstance(node, dict):
        for key, value in node.items():
            yield key, value
            yield from _walk_items(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk_items(value)


def test_cn_desktop_extra_bundles_every_desktop_backend():
    """cn-desktop must pre-bake all backends the frozen runtime exposes."""
    extra = _cn_desktop_extra()
    blob = "\n".join(extra)
    # Aggregated sub-extras
    for sub in (
        "web",
        "anthropic",
        "mcp",
        "computer-use",
        "exa",
        "firecrawl",
        "parallel-web",
        "ddgs",
        "feishu",
        "telegram",
    ):
        assert f"[{sub}]" in blob, f"cn-desktop is missing the {sub} extra"
    # [CN-fork] P-110: v0.23.6 dropped the dingtalk/wecom extras with the adapters; the mirrored
    # plugins' SDKs are listed directly.
    for dep in ("dingtalk-stream", "alibabacloud-dingtalk", "defusedxml"):
        assert any(e.startswith(dep) for e in extra), f"cn-desktop missing {dep}"
    # 微信 (weixin) has no dedicated extra — its adapter deps are listed directly
    assert any(e.startswith("aiohttp") for e in extra) or "[web]" in blob or "[feishu]" in blob, (
        "cn-desktop missing aiohttp (微信/feishu/wecom)"
    )


def test_runtime_workflow_freezes_anthropic_sdk_for_minimax_cn():
    """MiniMax-CN rides the Anthropic Messages transport; the SDK must ship."""
    workflow = _workflow_text()
    assert any("[anthropic]" in e for e in _cn_desktop_extra())
    assert "--collect-submodules anthropic" in workflow
    assert "--copy-metadata anthropic" in workflow
    assert "anthropic" in _frozen_verify_packages()


def _pyinstaller_options():
    build = _workflow_step_script("build", "Build self-contained executable")
    command = build.split("pyinstaller --noconfirm", 1)[1].replace("\\\n", "").splitlines()[0]
    argv = shlex.split(command)
    return set(pairwise(argv))


def test_runtime_socks_backends_and_offline_smoke(monkeypatch):
    """The same offline gate must run in the build env and inside the shipped executable."""
    import runpy

    options = _pyinstaller_options()
    assert ("--collect-submodules", "socksio") in options
    for module in ("socks", "urllib3.contrib.socks"):
        assert ("--hidden-import", module) in options
    for name in ("socksio", "PySocks", "urllib3"):
        assert ("--copy-metadata", name) in options
    smoke = "scripts/smoke_runtime_socks.py"
    assert f"python {smoke}" in _workflow_step_script("build", "Verify platform backends importable (build env)")
    assert f"__run-script {smoke}" in _workflow_step_script("build", "Verify frozen runtime backends")
    script = str(_repo_root() / smoke)
    runpy.run_path(script, run_name="__main__")
    for module in ("socksio", "socks", "urllib3.contrib.socks"):
        with monkeypatch.context() as patch:
            patch.setitem(sys.modules, module, None)
            with pytest.raises(ImportError):
                runpy.run_path(script, run_name="__main__")


def test_runtime_workflow_freezes_native_mcp_client():
    """Issue #16: the native MCP client SDK must ship in the frozen runtime."""
    workflow = _workflow_text()
    assert any("[mcp]" in e for e in _cn_desktop_extra())
    assert "--collect-submodules mcp" in workflow
    assert "--copy-metadata mcp" in workflow
    assert "mcp" in _frozen_verify_packages()


def test_runtime_workflow_builds_and_verifies_web_dist():
    """Issue #116: the frozen runtime must ship the dashboard SPA bundle."""
    workflow = _workflow_text()
    assert "Build web dashboard" in workflow
    assert "hermes_cli/web_dist/index.html not built" in workflow
    assert "--collect-data hermes_cli" in workflow
    assert "Verify frozen runtime resources" in workflow
    assert "hermes_cli/web_dist/index.html" in workflow


def test_runtime_workflow_freezes_computer_use_tooling():
    """Issue #106: Desktop-visible computer_use must be importable frozen."""
    workflow = _workflow_text()
    assert any("[computer-use]" in e for e in _cn_desktop_extra())
    assert "--collect-submodules tools" in workflow
    for mod in (
        "tools.computer_use_tool",
        "tools.computer_use.tool",
        "tools.computer_use.doctor",
        "tools.computer_use.cua_backend",
    ):
        assert mod in workflow
    assert "tools/computer_use_tool.py" in workflow
    assert "tools/computer_use/tool.py" in workflow
    assert "computer-use status" in workflow
    assert "cua-driver" not in "\n".join(_cn_desktop_extra())


def test_runtime_workflow_freezes_web_search_providers():
    """Issue #111: bundled Web providers and SDK metadata must ship frozen."""
    workflow = _workflow_text()
    extra = _cn_desktop_extra()
    for sub in ("exa", "firecrawl", "parallel-web", "ddgs"):
        assert any(f"[{sub}]" in e for e in extra), f"cn-desktop missing {sub}"
    for mod in ("plugins.web", "ddgs", "exa_py", "firecrawl", "parallel"):
        assert f"--collect-submodules {mod}" in workflow
    for dist in ("ddgs", "exa-py", "firecrawl-py", "parallel-web"):
        assert f"--copy-metadata {dist}" in workflow
    for pkg in ("ddgs", "exa_py", "firecrawl_py", "parallel_web"):
        assert pkg in _frozen_verify_packages()
    for plugin in ("brave_free", "ddgs", "exa", "firecrawl", "parallel", "searxng", "xai"):
        assert f"plugins.web.{plugin}" in workflow
        assert "plugins/web/$p/plugin.yaml" in workflow


def test_runtime_workflow_freezes_im_platform_backends():
    """飞书/钉钉/企微/微信 adapters must ship — they can't lazy-install frozen."""
    workflow = _workflow_text()
    # Feishu / DingTalk SDKs collected by PyInstaller
    for mod in ("dingtalk_stream", "alibabacloud_dingtalk"):
        assert f"--collect-submodules {mod}" in workflow, f"missing --collect-submodules {mod}"
    # lark_oapi 1.7.5 carries a broken subpackage, so its own hook collects the rest.
    assert "--hidden-import lark_oapi" in workflow
    assert (_repo_root() / "scripts/pyinstaller_hooks/hook-lark_oapi.py").is_file()
    # Shared adapter deps (Feishu webhook / WeCom / 微信)
    assert "--collect-submodules aiohttp" in workflow
    assert "--collect-submodules qrcode" in workflow
    # dist-info asserted in the frozen output
    verified = _frozen_verify_packages()
    for pkg in ("lark_oapi", "dingtalk_stream", "alibabacloud_dingtalk", "aiohttp", "qrcode", "defusedxml"):
        assert pkg in verified, f"verify step doesn't assert {pkg} dist-info"


def test_release_workflow_imports_migrated_platform_adapters_from_plugins():
    """[CN-fork] P-110: v0.23.6 moved 飞书/钉钉/企微/微信 out of core into catalog plugins. The CN
    runtime ships them from ``cn_plugin_mirror/`` (pinned catalog shas), so the build must bundle the
    mirror and refuse a mirror that drifted from the catalog pins. Guards the drift that broke
    runtime-v0.17.0-cn.3 (``ModuleNotFoundError: No module named 'gateway.platforms.feishu'``).
    """
    root = _repo_root()
    for name in ("feishu", "dingtalk", "wecom", "weixin"):
        assert not (root / "gateway" / "platforms" / f"{name}.py").exists()
        assert not (root / "plugins" / "platforms" / name).exists()
    mirror = yaml.safe_load((root / "cn_plugin_mirror" / "MIRROR.yaml").read_text(encoding="utf-8"))
    for name in ("feishu", "dingtalk", "wecom", "weixin", "qqbot"):
        assert name in mirror["plugins"], f"{name} is not mirrored for the offline runtime"
    for name in ("feishu", "dingtalk", "wecom", "weixin"):
        assert list((root / "cn_plugin_mirror").glob(f"*/*/*/{name}/adapter.py")), f"{name} adapter missing from the mirror"

    workflow = _workflow_text()
    for dead in ("gateway.platforms.feishu", "gateway.platforms.dingtalk", "gateway.platforms.wecom_callback"):
        assert dead not in workflow, f"release-runtime.yml still imports removed module {dead}"
    assert "scripts/cn_vendor_plugins.py\", \"--check" in workflow
    assert '--add-data "cn_plugin_mirror:cn_plugin_mirror"' in workflow


def test_runtime_workflow_verifies_backends_in_build_env_and_frozen_output():
    """The workflow fails fast if a backend's SDK is missing.

    Two gates: a build-env import smoke test (catches a missing extra dep) and a
    dist-info assert over the frozen output (catches a PyInstaller collect miss).
    """
    workflow = _workflow_text()
    assert "Verify platform backends importable (build env)" in workflow
    # [CN-fork] P-110: the IM adapters are mirrored catalog plugins; the gate checks the mirror pins.
    assert "cn_vendor_plugins.py" in workflow
    # The gate must not import IM adapters from their pre-migration location.
    assert "gateway.platforms.feishu" not in workflow
    assert "Verify frozen runtime backends" in workflow
    assert ".dist-info" in workflow


def test_runtime_workflow_bundles_openviking_provider_without_server_sdk():
    """OpenViking ships as an HTTP provider, not as the heavy server SDK.

    [CN-fork] P-110: the provider left core in v0.23.6; the runtime ships the catalog plugin from
    ``cn_plugin_mirror/``. It talks to an OpenViking service via httpx (a core dependency), so the
    runtime must not pull in the full openviking package or the openviking-server tree.
    """
    workflow = _workflow_text()
    extra = _cn_desktop_extra()
    pyproject = (_repo_root() / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
    plugin, = (_repo_root() / "cn_plugin_mirror").glob("volcengine/OpenViking/*/examples/hermes-plugin")
    provider = (plugin / "__init__.py").read_text(encoding="utf-8", errors="replace")
    manifest = (plugin / "plugin.yaml").read_text(encoding="utf-8", errors="replace")

    assert "pip_dependencies:" in manifest
    assert "  - httpx" in manifest
    assert "import httpx" in provider
    assert "import openviking" not in provider
    assert "from openviking" not in provider

    assert '--add-data "cn_plugin_mirror:cn_plugin_mirror"' in workflow
    assert "httpx" in pyproject
    assert not any("openviking" in dep.lower() for dep in extra), (
        "cn-desktop should not install the full openviking server SDK; "
        "the bundled provider only needs the core httpx dependency."
    )
    assert "--collect-submodules openviking" not in workflow
    assert "--copy-metadata openviking" not in workflow


def test_runtime_workflow_keeps_hindsight_optional():
    workflow = _workflow_text()
    assert not any("[hindsight]" in extra for extra in _cn_desktop_extra())
    for module in ("hindsight_client", "hindsight_client_api", "aiohttp_retry"):
        assert f"--exclude-module {module} " in workflow
        assert f"--collect-submodules {module} " not in workflow
    for dist in ("hindsight-client", "aiohttp-retry"):
        assert f"--copy-metadata {dist}" not in workflow
        assert dist.replace("-", "_") not in _frozen_verify_packages()
    assert "scripts/verify_optional_desktop_components.py" in workflow


def test_hindsight_extension_wheels_match_stable_lock():
    """[CN-fork] v0.23.6 dropped the hindsight extra, so uv.lock no longer pins hindsight-client;
    the aiohttp-retry wheel must still match the lock."""
    root = _repo_root()
    pins = json.loads((root / "tools/hindsight-wheels.json").read_text())
    packages = tomllib.loads((root / "uv.lock").read_text())["package"]
    expected = {}
    for package in packages:
        if package["name"] in {"aiohttp-retry", "hindsight-client"}:
            wheel, = package["wheels"]
            expected[wheel["url"].rsplit("/", 1)[-1]] = {
                "url": wheel["url"], "size": wheel["size"],
                "sha256": wheel["hash"].removeprefix("sha256:"),
            }
    assert expected, "aiohttp-retry left uv.lock"
    assert {name: pins[name] for name in expected} == expected
    assert set(pins) - set(expected) == {name for name in pins if name.startswith("hindsight_client-")}


@pytest.mark.xfail(strict=True, reason=(
    "[CN-fork] D-0061 (Enzo, 2026-12-07): the mirrored v0.23.6 hindsight plugin needs hindsight-client>=0.10.1, "
    "the frozen runtime keeps the pinned 0.6.1 wheel (tools/hindsight-wheels.json) on purpose; Desktop hides "
    "Hindsight for the 0.23 kernel instead of upgrading the wheel. This xfail turns into a failure (strict) "
    "the day the pin is upgraded, so the Desktop gate gets revisited then"))
def test_hindsight_client_pin_satisfies_mirrored_plugin():
    root = _repo_root()
    pins = json.loads((root / "tools/hindsight-wheels.json").read_text())
    pinned, = (Version(n.split("-")[1]) for n in pins if n.startswith("hindsight_client-"))
    pyproject, = (root / "cn_plugin_mirror").glob("vectorize-io/hindsight/*/hindsight-integrations/hermes/pyproject.toml")
    deps = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["dependencies"]
    spec, = (d.split("hindsight-client", 1)[1].split(";")[0].strip() for d in deps if d.startswith("hindsight-client"))
    assert pinned in SpecifierSet(spec)


def test_runtime_workflow_freezes_cloud_memory_provider_sdks():
    """The CN desktop frozen runtime pre-bakes hosted memory provider SDKs."""
    workflow = _workflow_text()
    extra = _cn_desktop_extra()

    # [CN-fork] P-110: v0.23.6 dropped the supermemory/mem0 extras; cn-desktop lists the SDKs directly.
    for dist in ("supermemory", "mem0ai"):
        assert any(e.startswith(dist) for e in extra), (
            f"cn-desktop extra is missing {dist} "
            "(frozen runtime cannot lazy-install memory provider SDKs)"
        )

    text = workflow
    start = text.index("for m in (") + len("for m in (")
    body = text[start : text.index("):", start)]
    import_list = body.replace("\n", " ").replace('"', " ").replace(",", " ").split()
    for mod in ("supermemory", "mem0"):
        assert mod in import_list, (
            f"release-runtime.yml build-env import smoke test does not "
            f"check {mod}; PyInstaller may bundle a missing SDK."
        )

    assert "--collect-submodules supermemory" in workflow
    assert "--collect-submodules mem0" in workflow
    assert "--collect-submodules mem0ai" not in workflow, (
        "mem0ai is the distribution name; the importable package is mem0."
    )
    assert "--copy-metadata supermemory" in workflow
    assert "--copy-metadata mem0ai" in workflow

    verified = _frozen_verify_packages()
    for pkg in ("supermemory", "mem0ai"):
        assert pkg in verified, (
            f"frozen-output verify list does not assert {pkg} dist-info"
        )


def test_runtime_workflow_signs_and_preserves_macos_frameworks():
    workflow = _workflow_text()

    assert "Normalize macOS framework layout" in workflow
    assert "scripts/normalize_macos_pyinstaller_runtime.py" in workflow
    assert "Prepare macOS signing credentials" in workflow
    assert "scripts/sign_macos_runtime_payload.sh" in workflow
    assert "zip -r -y" in workflow


def test_macos_runtime_executable_entitlements():
    scripts = _repo_root() / "scripts"
    assert plistlib.loads((scripts / "macos-runtime.entitlements.plist").read_bytes()) == {
        "com.apple.security.cs.allow-unsigned-executable-memory": True,
    }
    assert plistlib.loads((scripts / "macos-node.entitlements.plist").read_bytes()) == {
        "com.apple.security.cs.allow-jit": True,
    }


@pytest.mark.skipif(sys.platform == "win32", reason="The macOS signing script uses POSIX executable paths")
@pytest.mark.parametrize(("fault", "error"), [
    ("none", None),
    ("missing-node", "Missing bundled Node executable"),
    ("wrong-path", "Missing bundled Node executable"),
    ("missing-jit", "Incorrect entitlements"),
    ("extra-key", "Incorrect entitlements"),
    ("entitled-library", "Unexpected entitlements"),
])
def test_macos_signer_checks_its_final_payload(tmp_path, fault, error):
    """Mock signing for portable path/entitlement checks. Actual V8 needs hardened macOS."""
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is required to exercise the signing script")

    scripts = _repo_root() / "scripts"
    runtime = tmp_path / "runtime"
    node_bin = runtime / "node/bin"
    node_bin.mkdir(parents=True)
    main = runtime / "hermes-agent-cn-runtime-darwin-arm64"
    library = runtime / "libhelper.dylib"
    main.touch()
    library.touch()
    (runtime / "Helper.framework").mkdir()
    log = tmp_path / "signatures.log"
    tools = tmp_path / "tools"
    tools.mkdir()

    def executable(path, body):
        path.write_text(body)
        path.chmod(0o755)

    node = node_bin / "node"
    if fault != "missing-node":
        executable(runtime / "node-alternate" if fault == "wrong-path" else node,
                   "#!/bin/sh\n/bin/cat > /dev/null\n")
    for name in ("npm", "npx"):
        executable(node_bin / name, "#!/bin/sh\nexit 0\n")
    executable(tools / "file", "#!/bin/sh\necho Mach-O\n")
    executable(tools / "codesign", f"#!{sys.executable}\n" + """
import os, plistlib, sys
from pathlib import Path
args = sys.argv[1:]
path = Path(args[-1])
if args[0] == "--force":
    with open(os.environ["CODESIGN_LOG"], "a") as log:
        print(" ".join(args), file=log)
    if "--entitlements" in args:
        entitlement = Path(args[args.index("--entitlements") + 1])
        (Path(os.environ["FAKE_STORE"]) / path.name).write_bytes(entitlement.read_bytes())
elif args[0] == "-d":
    record = Path(os.environ["FAKE_STORE"]) / path.name
    values = plistlib.loads(record.read_bytes()) if record.exists() else {}
    fault = os.environ["FAULT"]
    if path.name == "node" and fault == "missing-jit":
        values.clear()
    if path.name == "node" and fault == "extra-key":
        values["extra"] = True
    if path.name == "libhelper.dylib" and fault == "entitled-library":
        values["com.apple.security.cs.allow-jit"] = True
    if values:
        sys.stdout.buffer.write(plistlib.dumps(values))
""")
    store = tmp_path / "entitlements"
    store.mkdir()
    env = {**os.environ, "APPLE_SIGNING_IDENTITY": "-", "CODESIGN_LOG": str(log),
           "FAKE_STORE": str(store), "FAULT": fault, "PATH": f"{tools}:{os.environ['PATH']}"}
    result = subprocess.run([bash, str(scripts / "sign_macos_runtime_payload.sh"), str(runtime)],
                            env=env, capture_output=True, text=True, check=False)
    if error:
        assert result.returncode != 0
        assert error in result.stderr
        return
    assert result.returncode == 0, result.stderr
    calls = [line for line in log.read_text().splitlines() if "--entitlements" in line]
    assert set(calls) == {
        f"--force --sign - --entitlements {scripts / 'macos-runtime.entitlements.plist'} {main}",
        f"--force --sign - --options runtime --entitlements {scripts / 'macos-node.entitlements.plist'} {node}",
    }


_REQUIRED_WIN32_PYWIN32_MODULES = (
    "ntsecuritycon",
    "pywintypes",
    "win32api",
    "win32con",
    "win32event",
    "win32file",
    "win32gui",
    "win32job",
    "win32security",
    "win32timezone",
    "winerror",
)


@pytest.mark.skipif(shutil.which("bash") is None, reason="workflow steps run in bash")
@pytest.mark.parametrize("platform,arch", [("win32", "x64"), ("darwin", "arm64"), ("linux", "x64")])
def test_runtime_workflow_freezes_windows_pywin32_hidden_imports_only_on_win32(tmp_path, platform, arch):
    """Frozen Windows runtimes must explicitly bundle pywin32 hidden imports (including
    ``win32timezone``, which pywin32 C extensions import dynamically inside
    ``win32file.GetFileInformationByHandle``), without adding them to POSIX builds."""
    build_env_script = _workflow_step_script("build", "Verify platform backends importable (build env)")
    assert 'sys.platform == "win32"' in build_env_script
    for mod in _REQUIRED_WIN32_PYWIN32_MODULES:
        assert f'"{mod}"' in build_env_script, f"build-env import gate missing {mod}"

    args_out = tmp_path / "pyinstaller-args.json"
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "pyinstaller").write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "pathlib.Path(os.environ['PYINSTALLER_ARGS_OUT']).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
        "name = sys.argv[sys.argv.index('--name') + 1]\n"
        "(pathlib.Path('dist') / name).mkdir(parents=True, exist_ok=True)\n",
        encoding="utf-8",
    )
    (tools / "pyinstaller").chmod(0o755)
    (tools / "python").write_text(f"#!{sys.executable}\nimport sys\nsys.exit(0)\n", encoding="utf-8")
    (tools / "python").chmod(0o755)
    (tools / "git").write_text("#!/bin/sh\necho 0123456789abcdef0123456789abcdef01234567\n", encoding="utf-8")
    (tools / "git").chmod(0o755)

    script = _workflow_step_script("build", "Build self-contained executable")
    replacements = {
        "${{ matrix.platform }}": platform,
        "${{ matrix.arch }}": arch,
        "${{ steps.meta.outputs.kernel_version }}": "1.0.3",
        "${{ steps.meta.outputs.runtime_version }}": "1.0.3-cn.12",
    }
    for old, new in replacements.items():
        script = script.replace(old, new)

    env = {
        **os.environ,
        "PATH": f"{tools}:{os.environ.get('PATH', '')}",
        "PYINSTALLER_ARGS_OUT": str(args_out),
    }
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    argv = json.loads(args_out.read_text(encoding="utf-8-sig"))
    hidden_imports = {
        argv[index + 1]
        for index in range(len(argv) - 1)
        if argv[index] == "--hidden-import"
    }
    if platform == "win32":
        missing = sorted(set(_REQUIRED_WIN32_PYWIN32_MODULES) - hidden_imports)
        assert not missing, f"win32 PyInstaller command missing --hidden-import for: {missing}"
    else:
        leaked = sorted(set(_REQUIRED_WIN32_PYWIN32_MODULES) & hidden_imports)
        assert not leaked, f"{platform} PyInstaller command must not include win32 hidden imports: {leaked}"


def test_runtime_workflow_has_windows_frozen_pywin32_smoke_gate():
    """The release workflow must run a real frozen-exe Windows pywin32 + host_rendezvous smoke
    gate before zipping the artifact so missing implicit pywin32 modules fail the build."""
    workflow = yaml.safe_load(_workflow_text())
    steps = workflow["jobs"]["build"]["steps"]
    names = [step.get("name") for step in steps]
    gate_name = "Verify frozen Windows pywin32 and host rendezvous"
    assert gate_name in names, f"release-runtime.yml missing {gate_name!r} step"
    gate_index = names.index(gate_name)
    assert names.index("Build self-contained executable") < gate_index < names.index("Zip artifact")

    gate_step = steps[gate_index]
    assert gate_step.get("if") == "matrix.platform == 'win32'"
    script = gate_step["run"]
    assert "__run-script scripts/smoke_runtime_windows_pywin32.py" in script
    assert "|| true" not in script
    assert not gate_step.get("continue-on-error")
    assert (_repo_root() / "scripts" / "smoke_runtime_windows_pywin32.py").is_file()


def test_smoke_runtime_no_respawn_verifies_dashboard_rendezvous(tmp_path):
    """Dashboard respawn smoke must verify non-empty host-serve.token and consistent host-serve.json."""
    from scripts.smoke_runtime_no_respawn import verify_dashboard_rendezvous

    lock_dir = tmp_path / "gateway-locks"
    lock_dir.mkdir()
    token = "smoke-session-token-1234"
    fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    record = {
        "role": "serve",
        "pid": 4242,
        "host": "127.0.0.1",
        "port": 9119,
        "protocolVersion": 1,
        "tokenFingerprint": fingerprint,
    }

    # Missing both files fails.
    with pytest.raises(RuntimeError, match="host-serve.token"):
        verify_dashboard_rendezvous(lock_dir, port=9119, pid=4242)

    # 0-byte leftover token (the exact cn.11 failure symptom) fails.
    (lock_dir / "host-serve.token").write_text("", encoding="utf-8")
    with pytest.raises(RuntimeError, match="empty"):
        verify_dashboard_rendezvous(lock_dir, port=9119, pid=4242)

    # Non-empty token without host-serve.json fails.
    (lock_dir / "host-serve.token").write_text(token, encoding="utf-8")
    with pytest.raises(RuntimeError, match="host-serve.json"):
        verify_dashboard_rendezvous(lock_dir, port=9119, pid=4242)

    # Mismatched fingerprint fails.
    (lock_dir / "host-serve.json").write_text(
        json.dumps({**record, "tokenFingerprint": "deadbeef00000000"}), encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="tokenFingerprint"):
        verify_dashboard_rendezvous(lock_dir, port=9119, pid=4242)

    # Valid non-empty token + matching record succeeds.
    (lock_dir / "host-serve.json").write_text(json.dumps(record), encoding="utf-8")
    verify_dashboard_rendezvous(lock_dir, port=9119, pid=4242)


def test_runtime_workflow_p0_caching_scoping_and_platform_plan():
    """Verify P0 release-runtime optimizations preserve signing and release invariants."""
    workflow = yaml.safe_load(_workflow_text())
    build = workflow["jobs"]["build"]
    # Signing key must not sit in job-level env (least-privilege scoping).
    assert "RUNTIME_SIGN_PRIVATE_KEY_PEM" not in (build.get("env") or {})
    scoped_steps = [
        step["name"]
        for step in build["steps"]
        if "RUNTIME_SIGN_PRIVATE_KEY_PEM" in (step.get("env") or {})
    ]
    assert scoped_steps == ["Resolve runtime version + channel", "Sign manifest"]
    for step in build["steps"]:
        if step.get("name") in scoped_steps:
            assert step["env"]["RUNTIME_SIGN_PRIVATE_KEY_PEM"] == (
                "${{ secrets.RUNTIME_SIGN_PRIVATE_KEY_V2_PEM || secrets.RUNTIME_SIGN_PRIVATE_KEY_PEM }}"
            )

    # Explicit uv, Intel OpenSSL, and Intel cryptography wheel caches exist.
    step_names = [step.get("name") for step in build["steps"]]
    assert "Cache release uv downloads and wheels" in step_names
    assert "Cache Intel macOS static OpenSSL" in step_names
    assert "Cache Intel macOS cryptography wheel" in step_names
    assert "Verify Intel crypto linkage and compatibility" in step_names

    # macOS signing skips inline Node smoke; Node V8/WASM smoke runs outside Apple signing env.
    sign_script = _workflow_step_script("build", "Sign macOS runtime payload")
    assert "--skip-node-smoke" in sign_script
    node_smoke = _workflow_step_script("build", "Verify bundled Node runtime + TUI")
    assert "WebAssembly.Module" in node_smoke

    # Windows uses fast multithreaded 7z with Compress-Archive fallback, and artifact upload skips double-deflate.
    zip_script = _workflow_step_script("build", "Zip artifact")
    assert "7z a -tzip -mx=1 -mmt=on" in zip_script
    assert "Compress-Archive" in zip_script
    upload_step = next(s for s in build["steps"] if s.get("name") == "Upload artifacts")
    assert upload_step["with"]["compression-level"] == 0

    assert set(workflow.get("on", workflow.get(True))) == {"workflow_dispatch"}
    assert workflow["jobs"]["release"]["if"] == "needs.plan.outputs.run_release_join == 'true'"


@pytest.mark.skipif(shutil.which("bash") is None, reason="workflow steps run in bash")
@pytest.mark.parametrize("platforms,recovery", [
    ("all", False), ("daily", False), ("linux-x64", False), ("win32-x64", False),
    ("darwin-arm64", False), ("darwin-x64", False), ("darwin-x64", True),
])
def test_runtime_dispatch_selects_platforms_and_forces_full_recovery(tmp_path, platforms, recovery):
    script = _workflow_step_script("plan", "Plan runtime build matrix")
    script = script.replace("python3 -", f"{shlex.quote(sys.executable)} -", 1)
    output = tmp_path / "plan"
    env = {**os.environ, "GITHUB_OUTPUT": str(output), "PLATFORMS": platforms, "RECOVERY_SHA": "a" * 40 if recovery else ""}
    subprocess.run(["bash", "-e", "-c", script], env=env, check=True)
    result = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    targets = {f"{row['platform']}-{row['arch']}" for row in json.loads(result["matrix"])["include"]}
    daily = {"win32-x64", "darwin-arm64"}
    if recovery or platforms == "all":
        assert targets == daily | {"darwin-x64", "linux-x64"}
        assert result["run_release_join"] == "true"
    else:
        assert targets == (daily if platforms == "daily" else {platforms})
        assert result["run_release_join"] == "false"


@pytest.mark.skipif(shutil.which("bash") is None, reason="workflow steps run in bash")
@pytest.mark.parametrize("platform,arch", [("darwin", "x64"), ("darwin", "arm64"), ("linux", "x64")])
def test_runtime_audits_gate_the_packaged_tree_before_zip(platform, arch):
    steps = yaml.safe_load(_workflow_text())["jobs"]["build"]["steps"]
    names = [step.get("name") for step in steps]
    name = "Audit Linux GLIBC requirements" if platform == "linux" else "Record macOS binary deployment requirements"
    assert names.index("Stage bundled Node runtime + TUI into payload") < names.index(name) < names.index("Zip artifact")
    step = steps[names.index(name)]
    assert step["if"] == f"matrix.platform == '{platform}'"
    script = step["run"].replace("${{ matrix.platform }}", platform).replace("${{ matrix.arch }}", arch)
    argv = subprocess.check_output(
        ["bash", "-e", "-c", "python() { printf '%s\\n' \"$@\"; }\n" + script],
        env={**os.environ, "AUDIT_ROOT": "."}, text=True,
    ).splitlines()
    assert argv[1] == f"dist/hermes-agent-cn-runtime-{platform}-{arch}"
    assert argv[argv.index("--output") + 1].startswith("diagnostics/")
    if platform == "linux":
        assert argv[0] == "./scripts/audit_linux_glibc.py"
        assert argv[argv.index("--max-glibc") + 1] == "2.35"
    else:
        assert argv[0] == "./scripts/audit_macos_deployment_targets.py"
        assert argv[argv.index("--max-minimum") + 1] == "14.0"
        assert argv[argv.index("--required-arch") + 1] == ("x86_64" if arch == "x64" else arch)
        prefixes = {value for flag, value in pairwise(argv) if flag == "--forbid-dylib-prefix"}
        assert {"/opt/homebrew/", "/usr/local/", "/Users/"} <= prefixes


def test_runtime_workflow_freezes_telegram_sdk_and_webhooks():
    """[CN-fork] P-210: frozen desktop runtime must bundle python-telegram-bot[webhooks] and tornado."""
    workflow = _workflow_text()
    pyproject = tomllib.loads((_repo_root() / "pyproject.toml").read_text(encoding="utf-8", errors="replace"))
    optional = pyproject["project"]["optional-dependencies"]
    assert any("[telegram]" in e for e in optional["cn-desktop"])
    assert any(spec.startswith("python-telegram-bot[webhooks]==") for spec in optional["telegram"])

    start = workflow.index("for m in (") + len("for m in (")
    body = workflow[start : workflow.index("):", start)]
    import_list = body.replace("\n", " ").replace('"', " ").replace(",", " ").split()
    for mod in ("telegram", "tornado"):
        assert mod in import_list, f"build-env import gate missing {mod}"

    for mod in ("telegram", "tornado", "plugins.platforms.telegram"):
        assert f"--collect-submodules {mod}" in workflow, f"missing --collect-submodules {mod}"
    for dist in ("python-telegram-bot", "tornado"):
        assert f"--copy-metadata {dist}" in workflow, f"missing --copy-metadata {dist}"
    verified = _frozen_verify_packages()
    for pkg in ("python_telegram_bot", "tornado"):
        assert pkg in verified, f"frozen-output verify list does not assert {pkg} dist-info"
    assert "__run-script scripts/smoke_runtime_core.py" in workflow
    assert "__run-script scripts/smoke_runtime_bundled_plugins.py" in workflow


def test_frozen_runtime_excludes_gpl_codec_wheels():
    options = _pyinstaller_options()
    for name in ("pillow_heif", "_pillow_heif", "av"):
        assert ("--exclude-module", name) in options
        assert ("--collect-all", name) not in options


def test_frozen_runtime_ships_replaceable_telegram_and_licenses():
    import runpy

    options = _pyinstaller_options()
    hooks = "scripts/pyinstaller_hooks"
    assert ("--additional-hooks-dir", hooks) in options
    assert ("--runtime-hook", f"{hooks}/runtime-components.py") in options
    assert ("--collect-submodules", "telegram") in options
    assert ("--copy-metadata", "python-telegram-bot") in options
    assert runpy.run_path(str(_repo_root() / hooks / "hook-telegram.py"))["module_collection_mode"] == "py"
    assert ("--add-data", "packaging/python-telegram-bot:legal/python-telegram-bot") in options
    folder = _repo_root() / "packaging/python-telegram-bot"
    readme = (folder / "README.zh-CN.md").read_text(encoding="utf-8")
    assert "<HERMES_HOME>/overrides/python/telegram/" in readme
    assert "hermes doctor" in readme
    assert (folder / "GPL-3.0.txt").read_bytes() == (_repo_root() / "packaging/edge-tts/GPL-3.0.txt").read_bytes()
    # GNU's complete lgpl-3.0.txt, normalized to LF even on a CRLF checkout.
    lgpl = (folder / "LGPL-3.0.txt").read_text(encoding="utf-8").encode()
    assert hashlib.sha256(lgpl).hexdigest() == "e3a994d82e644b03a792a930f574002658412f62407f5fee083f2555c5f23118"


def test_frozen_runtime_discloses_dashboard_and_bundled_components():
    assert ("--add-data", "packaging/THIRD_PARTY_NOTICES.md:legal") in _pyinstaller_options()
    notice = (_repo_root() / "packaging/THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    dashboard = next(paragraph for paragraph in notice.split("\n\n") if "`gsap`" in paragraph)
    for term in ("3.15.0", "Webflow", "GSAP Standard", "non-OSI", "https://gsap.com/standard-license/",
                 "hermes_cli/web_dist", "@nous-research/ui", "可选同级依赖", "构建", "未使用"):
        assert term in dashboard
    for term in ("python-telegram-bot", "edge-tts", "node/LICENSE", "ripgrep"):
        assert term in notice


@pytest.mark.skipif(shutil.which("bash") is None, reason="workflow steps run in bash")
def test_frozen_license_gate_rejects_missing_files_and_banned_wheel_payloads(tmp_path):
    script = _workflow_step_script("build", "Verify frozen runtime licenses and exclusions")
    script = script.replace("${{ matrix.platform }}", "linux").replace("${{ matrix.arch }}", "x64")
    root = tmp_path / "dist/hermes-agent-cn-runtime-linux-x64"
    internal = root / "_internal"
    required = [
        internal / "telegram/__init__.py",
        internal / "legal/THIRD_PARTY_NOTICES.md",
        *(internal / "legal/python-telegram-bot" / name for name in ("README.zh-CN.md", "LGPL-3.0.txt", "GPL-3.0.txt")),
    ]
    for path in required:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("present", encoding="utf-8")

    def verify():
        command = ["bash", "-e", "-o", "pipefail", "-c", script]
        return subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=False)

    result = verify()
    assert result.returncode == 0, result.stdout + result.stderr
    for path in required:
        path.unlink()
        assert verify().returncode != 0, path
        path.write_text("present", encoding="utf-8")
    for name in ("libX265.217.dylib", "LIBx264.DLL", "_PILLOW_heif.pyd", "libHEIF.so"):
        path = internal / "telegram" / name
        path.touch()
        assert verify().returncode != 0, name
        path.unlink()
    (root / "bundled-Pillow-Heif-1.8.1.dist-info").mkdir()
    assert verify().returncode != 0


@pytest.mark.skipif(shutil.which("bash") is None, reason="workflow steps run in bash")
@pytest.mark.parametrize("platform,pkg", [("linux", "linux-x64"), ("win32", "win-x64")])
def test_stage_bundled_node_requires_license_on_every_platform(tmp_path, platform, pkg):
    script = _workflow_step_script("build", "Stage bundled Node runtime + TUI into payload")
    script = script.replace("${{ matrix.platform }}", platform).replace("${{ matrix.arch }}", "x64")
    # Stand in for archive downloads and extraction. Exercise the actual copy and guard.
    script = "NODE_RUNTIME_VERSION=1\ncurl() { :; }\ntar() { :; }\npython() { :; }\n" + script
    src = tmp_path / f"node-v1-{pkg}"
    (src / "bin").mkdir(parents=True)
    (src / "lib").mkdir()
    (tmp_path / "ui-tui/dist/scripts").mkdir(parents=True)
    (tmp_path / "ui-tui/dist/entry.js").touch()
    command = ["bash", "-e", "-o", "pipefail", "-c", script]
    assert subprocess.run(command, cwd=tmp_path, capture_output=True, check=False).returncode != 0
    (src / "LICENSE").write_text("node terms", encoding="utf-8")
    subprocess.run(command, cwd=tmp_path, capture_output=True, check=True)
    dest = tmp_path / f"dist/hermes-agent-cn-runtime-{platform}-x64/node"
    assert (dest / "LICENSE").read_text(encoding="utf-8") == "node terms"


@pytest.mark.skipif(shutil.which("bash") is None, reason="workflow steps run in bash")
@pytest.mark.parametrize("platform,library", [("darwin", "renamed.dylib"), ("linux", "renamed.so.1")])
def test_frozen_gate_detects_codec_links_even_when_file_is_absent(tmp_path, platform, library):
    script = _workflow_step_script("build", "Verify frozen runtime licenses and exclusions")
    script = script.replace("${{ matrix.platform }}", platform).replace("${{ matrix.arch }}", "x64")
    internal = tmp_path / f"dist/hermes-agent-cn-runtime-{platform}-x64/_internal"
    (internal / "telegram").mkdir(parents=True)
    (internal / "telegram/__init__.py").touch()
    shutil.copytree(_repo_root() / "packaging", internal / "legal")
    (internal / library).touch()
    inspector = 'otool() { test "$1" = -L && echo "$LINKS"; }\nldd() { echo "$LINKS"; }\n'
    command = ["bash", "-e", "-o", "pipefail", "-c", inspector + script]
    for links in ("libc.so", "libX264.so => not found", "@loader_path/libx265.dylib"):
        result = subprocess.run(command, cwd=tmp_path, env={**os.environ, "LINKS": links}, capture_output=True, check=False)
        assert (result.returncode == 0) == (links == "libc.so"), result.stderr


def test_runtime_workflow_stages_optional_skills_into_frozen_payload():
    """[CN-fork] P-215: frozen desktop runtime must stage optional-skills/ into _internal/optional-skills."""
    stage_script = _workflow_step_script("build", "Stage bundled plugin/tool resources into payload")
    assert '"optional-skills"' in stage_script
    verify_script = _workflow_step_script("build", "Verify frozen runtime resources")
    assert "$internal/optional-skills" in verify_script


def test_only_explicit_recovery_creates_a_verified_draft_with_notes():
    steps = yaml.safe_load(_workflow_text())["jobs"]["release"]["steps"]
    assert not any(step.get("uses", "").startswith("softprops/action-gh-release@") for step in steps)
    (recovery,) = (step for step in steps if "gh release create" in step.get("run", ""))
    assert recovery["if"] == "github.event_name == 'workflow_dispatch' && inputs.recovery_source_sha != ''"
    assert {"--draft", "--verify-tag", "--generate-notes", "--latest=false"} <= set(shlex.split(recovery["run"]))
