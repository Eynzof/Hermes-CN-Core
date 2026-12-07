"""[CN-fork] 9085490d66: the channel-config hold never flags a plugin platform's bare home block."""

from gateway.channel_config import invalid_channel_blocks
from gateway.config import Platform
from gateway.platform_registry import PlatformEntry, platform_registry


def test_plugin_platform_home_stays_valid_after_its_plugin_unregisters():
    doc = {"platforms": {"homeassistant": {"home_channel": {"chat_id": "home-1"}}}}
    assert invalid_channel_blocks(doc) == set()
    platform_registry.register(PlatformEntry(name="homeassistant", label="Home Assistant",
                                             adapter_factory=lambda cfg: None, check_fn=lambda: True))
    try:
        Platform("homeassistant")  # leaves a dynamic member behind, as a delivery through the plugin does
    finally:
        platform_registry.unregister("homeassistant")
    assert invalid_channel_blocks(doc) == set()


def test_builtin_platform_block_is_still_fully_parsed():
    assert invalid_channel_blocks({"platforms": {"telegram": {"home_channel": {"chat_id": "h"}}}}) == {"telegram"}
    assert invalid_channel_blocks(
        {"platforms": {"telegram": {"home_channel": {"chat_id": "h", "platform": "telegram"}}}}) == set()
