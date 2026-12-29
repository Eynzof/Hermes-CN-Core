"""The transport cannot claim a Home before routing and gateway admission."""
from types import SimpleNamespace

import pytest

from gateway.config import PlatformConfig
from tests.cn_plugin_mirror.conftest import load_mirror_plugin


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["dm", "group"])
async def test_yuanbao_defers_home_selection_until_after_dispatch(kind, monkeypatch):
    from gateway import config
    from gateway.platform_registry import PlatformEntry, platform_registry

    mod = load_mirror_plugin("yuanbao", "adapter")
    pipeline = mod.InboundPipelineBuilder.build()
    written = []
    monkeypatch.setattr(config, "persist_home_channel", written.append)
    monkeypatch.setattr(mod, "_yb_secret", lambda *args: "")
    monkeypatch.setenv("YUANBAO_HOME_CHANNEL", "")
    adapter = SimpleNamespace(name="test", config=PlatformConfig(), _auto_sethome_done=False,
                              _sender_may_designate_home=lambda ctx: True)
    ctx = SimpleNamespace(adapter=adapter, chat_id="candidate", chat_name="test", chat_type=kind)
    # Supply an accepted chat, stop at the next stage before any real network or delivery.
    for name in pipeline.middleware_names:
        if name == "group-at-guard":
            pipeline.remove(name)
            break
        pipeline.remove(name)

    async def stop(ctx, next_fn):
        return None

    pipeline.use_before("group-attribution", "stop", stop)
    platform_registry.register(PlatformEntry(name="yuanbao", label="Yuanbao",
                                              adapter_factory=lambda cfg: adapter, check_fn=lambda: True))
    try:
        await pipeline.execute(ctx)
    finally:
        platform_registry.unregister("yuanbao")
    assert written == [] and adapter.config.home_channel is None
