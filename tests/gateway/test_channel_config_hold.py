"""Channel selection and diagnostics only, with disposable profiles and no adapters."""
import pytest

from gateway.channel_config import PARTIAL, RESTART, UNREADABLE, channel_config_notice, channel_is_held
from gateway.config import Platform, load_gateway_config


@pytest.fixture
def files(tmp_path, monkeypatch):
    home, managed = tmp_path / "profile", tmp_path / "managed"
    home.mkdir()
    managed.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    (home / "gateway.json").write_text('{"platforms":{"signal":{"enabled":true},"api_server":{"enabled":true}}}')
    return home, home / "config.yaml", managed / "config.yaml"


@pytest.mark.parametrize("layer", ["user", "managed"])
def test_bad_layer_holds_new_channels_and_preserves_previous_config(files, layer):
    home, user, managed = files
    user.write_text("streaming: {cursor: before}\n")
    before = load_gateway_config()
    assert before.platforms[Platform.SIGNAL].enabled
    file = user if layer == "user" else managed
    file.write_bytes(b"display: [\n")
    broken = file.read_bytes()
    with pytest.raises(Exception):
        load_gateway_config(strict=True)

    after = load_gateway_config()
    assert after.channel_config_notice == UNREADABLE
    assert not after.platforms[Platform.SIGNAL].enabled
    assert after.platforms[Platform.API_SERVER].enabled
    assert channel_config_notice(home) == UNREADABLE
    assert channel_is_held(home, "signal")
    assert before.streaming.cursor == "before"
    assert before.platforms[Platform.SIGNAL].enabled
    assert file.read_bytes() == broken

    file.write_text("streaming: {cursor: repaired}\n")
    assert channel_config_notice(home, startup_notice=True) == RESTART
    assert load_gateway_config().channel_config_notice is None
    assert load_gateway_config().platforms[Platform.SIGNAL].enabled


def test_healthy_siblings_managed_priority_and_missing_files(files):
    home, user, managed = files
    assert load_gateway_config().platforms[Platform.SIGNAL].enabled
    user.write_text("platforms: {signal: {enabled: false}, telegram: {extra: wrong}}\n")
    managed.write_text("platforms: {signal: {enabled: true}}\n")
    cfg = load_gateway_config()
    assert cfg.channel_config_notice.startswith(PARTIAL)
    assert "telegram" in cfg.channel_config_notice
    assert "signal" not in cfg.channel_config_notice
    assert cfg.platforms[Platform.SIGNAL].enabled
    assert not cfg.platforms[Platform.TELEGRAM].enabled
    assert channel_is_held(home, "telegram") and not channel_is_held(home, "signal")
    user.unlink()
    managed.write_text("platforms: {signal: {enabled: false}}\n")
    assert not load_gateway_config().platforms[Platform.SIGNAL].enabled
    assert channel_config_notice(home) is None


def test_runtime_hold_flag_clears_on_shutdown(files):
    from gateway.status import read_runtime_status, write_runtime_status
    write_runtime_status(gateway_state="running", channel_start_held=True)
    assert read_runtime_status()["channel_start_held"] is True
    write_runtime_status(gateway_state="stopped")
    assert read_runtime_status()["channel_start_held"] is False


def test_legacy_windows_comments_preserve_user_and_managed_values(files):
    from hermes_cli.managed_scope import apply_managed_overlay
    home, user, managed = files
    user.write_bytes("# 工作配置\nplatforms: {signal: {enabled: false}}\nstreaming: {cursor: user}\n".encode("gbk"))
    assert load_gateway_config().streaming.cursor == "user"
    assert not load_gateway_config().platforms[Platform.SIGNAL].enabled
    managed.write_bytes("# 管理员配置\nplatforms: {signal: {enabled: true}}\nstreaming: {cursor: admin}\n".encode("gbk"))
    assert apply_managed_overlay({})["streaming"]["cursor"] == "admin"
    candidate = load_gateway_config(strict=True)
    assert candidate.streaming.cursor == "admin"
    assert candidate.platforms[Platform.SIGNAL].enabled
    assert channel_config_notice(home) is None
