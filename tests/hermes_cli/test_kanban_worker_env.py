"""The worker client's environment is an allowlist of host plumbing (``kanban_worker_env``)."""

from hermes_cli.kanban_worker_env import worker_client_env


def test_keeps_host_plumbing_and_hermes_location(tmp_path):
    env = {"PATH": "/bin", "HOME": "/home/u", "LC_ALL": "C.UTF-8", "HTTPS_PROXY": "http://p",
           "https_proxy": "http://p", "HERMES_HOME": "/h", "XDG_RUNTIME_DIR": "/run/user/1",
           "XDG_STATE_HOME": "/s", "HERMES_GATEWAY_LOCK_DIR": "/locks", "HERMES_DISABLE_LAZY_INSTALLS": "1",
           "SSH_AUTH_SOCK": "/run/user/1/ssh-agent.sock", "DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0",
           "XAUTHORITY": "/home/u/.Xauthority"}
    assert worker_client_env(env, tmp_path / "assignee") == env


def test_drops_everything_else(tmp_path):
    env = {"PATH": "/bin", "SERVICE_TOKEN": "t", "GITHUB_TOKEN": "g", "HERMES_MODEL": "m",
           "TERMINAL_ENV": "docker", "HERMES_TUI": "1", "HERMES_SESSION_PLATFORM": "telegram",
           "MY_PASSTHROUGH_VAR": "v", "XDG_ACTIVATION_TOKEN": "a", "XDG_SERVICE_TOKEN": "x"}
    assert worker_client_env(env, tmp_path / "assignee") == {"PATH": "/bin"}


def test_keeps_the_instance_config_deployment_and_managed_dir(tmp_path, monkeypatch):
    """The config backend's deployment (which backend, plane and instance) and the managed-scope
    directory are the instance's, not a profile's: a gateway the client cold-starts for the assignee
    without them reads the assignee's config from the file backend, or loses the admin overlay."""
    monkeypatch.setenv("HERMES_CONFIG_BACKEND", "remote")
    deployment = {"HERMES_CONFIG_BACKEND": "remote", "HERMES_CONFIG_REMOTE_URL": "https://plane.example",
                  "HERMES_CONFIG_INSTANCE_ID": "inst-1", "HERMES_MANAGED_DIR": str(tmp_path / "managed")}
    env = {"PATH": "/bin", **deployment, "SERVICE_TOKEN": "t"}
    assert worker_client_env(env, tmp_path / "assignee") == {"PATH": "/bin", **deployment}


def test_never_keeps_the_config_plane_credential(tmp_path, monkeypatch):
    """The deployment is kept, its credential is not: the assignee resolves its own and fails closed."""
    from plugins.config_backends.remote.credentials import PLANE_CREDENTIAL_ENV_NAMES

    monkeypatch.setenv("HERMES_CONFIG_BACKEND", "remote")
    deployment = {"HERMES_CONFIG_BACKEND", "HERMES_CONFIG_REMOTE_URL", "HERMES_CONFIG_INSTANCE_ID"}
    credentials = sorted(PLANE_CREDENTIAL_ENV_NAMES - deployment)
    assert credentials, "the remote backend names at least one credential"
    env = {"PATH": "/bin", "HERMES_CONFIG_BACKEND": "remote", **{name: "secret" for name in credentials}}
    assert worker_client_env(env, tmp_path / "assignee") == {"PATH": "/bin", "HERMES_CONFIG_BACKEND": "remote"}


def test_a_named_profiles_worker_and_the_gateway_it_starts_keep_the_desktop_marker(tmp_path, monkeypatch):
    """[CN-fork] P-147: the CN Desktop stops, on quit, the workers and gateways carrying its marker."""
    import subprocess
    from pathlib import Path
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd
    from terminal_backends.local import gateway_child_env

    root = tmp_path / ".hermes"
    profile = root / "profiles" / "coder"
    profile.mkdir(parents=True)
    for home in (root, profile):
        (home / "config.yaml").write_text("model:\n  default: test/model\n  provider: openrouter\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_DESKTOP_MANAGED", "1")
    monkeypatch.setattr("hermes_cli.kanban_worker_preflight.refuse_unresolved_model", lambda *_a: None)
    kb.init_db()
    spawned = {}

    class Proc:
        pid = 4242
    monkeypatch.setattr(subprocess, "Popen", lambda _cmd, **kw: spawned.update(kw["env"]) or Proc())
    from hermes_cli import kanban_db_connect as kbc
    with kbc.connect_closing() as conn:
        task = kb.claim_task(conn, kb.create_task(conn, title="card", assignee="coder"))
    kbd._default_spawn(task, str(tmp_path))
    assert spawned["HERMES_DESKTOP_MANAGED"] == "1"
    assert gateway_child_env(profile, base=dict(spawned))["HERMES_DESKTOP_MANAGED"] == "1"
