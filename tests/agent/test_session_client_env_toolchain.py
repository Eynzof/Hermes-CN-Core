"""A shell-launched session's build/test configuration reaches its tools.

hermes_defection.md H-3/H-7: the benchmark runner exports the project's setup in the environment of
the `hermes -z` process (`PYTHONPATH=src`, `MAVEN_ARGS=-s settings.xml -Dmaven.repo.local=...`,
`JAVA_HOME`), but the session attached to the already-running gateway kept the *daemon's* environment
— the allowlist carried only PATH/venv/nvm-style names. `python -m pytest` then lost `src` (two failed
calls per pytest task) and every `mvn` lost the offline settings/repo (three failed calls per Java
task). These are the contract tests for the widened allowlist.
"""
from agent import session_client_env as sce


def _rules():
    return sce.client_env_rules({}, local=True)


def test_collect_client_env_carries_build_and_test_configuration():
    environ = {
        "PATH": "/client/bin",
        "JAVA_HOME": "/jdk11",
        "PYTHONPATH": "src",
        "PYTHONNOUSERSITE": "1",
        "MAVEN_ARGS": "-s /be/settings.xml -Dmaven.repo.local=/be/m2",
        "MAVEN_OPTS": "-Xmx1g",
        "GRADLE_OPTS": "-Xmx1g",
        "NODE_OPTIONS": "--max-old-space-size=4096",
        "npm_config_registry": "https://registry.invalid",
        "NPM_CONFIG_PRODUCTION": "false",
        "GOFLAGS": "-mod=mod",
        "CFLAGS": "-O2",
        "TMPDIR": "/tmp/scratch",
    }
    kept = sce.collect_client_env(environ, config={})
    for name, value in environ.items():
        assert kept.get(name) == value, name


def test_collect_client_env_still_drops_secrets_hermes_names_and_unknowns():
    environ = {
        "NPM_CONFIG__AUTH": "secret",
        "NODE_AUTH_TOKEN": "secret",
        "HERMES_HOME": "/home/hermes",
        "HERMES_YOLO_MODE": "1",
        "SOME_UNRELATED_VAR": "x",
    }
    kept = sce.collect_client_env(environ, config={})
    assert kept == {}


def test_an_attached_session_tools_see_the_clients_pythonpath_and_maven_args():
    client = {"PATH": "/client/bin", "PYTHONPATH": "src",
              "MAVEN_ARGS": "-s /be/settings.xml -Dmaven.repo.local=/be/m2"}
    rules = _rules()
    gateway_env = {"PATH": "/gateway/bin", "HOME": "/home/u", "MAVEN_ARGS": "-o"}
    frozen = sce.accept_client_env(client, {}, local=True)
    with sce.client_env_scope(frozen, local=True, rules=rules):
        env = sce.toolchain_environ(base=gateway_env)
    assert env["PATH"] == "/client/bin"
    assert env["PYTHONPATH"] == "src"
    # the session's own value wins over the daemon's, and the rest of the daemon env is kept
    assert env["MAVEN_ARGS"] == "-s /be/settings.xml -Dmaven.repo.local=/be/m2"
    assert env["HOME"] == "/home/u"


def test_an_unbound_session_keeps_the_process_environment_unchanged():
    base = {"PATH": "/bin", "PYTHONPATH": "src", "MAVEN_ARGS": "-o"}
    assert sce.toolchain_environ(base=base) == base
