"""The local fallback and the gateway-backed CLI both submit a single unmodified prompt."""
from types import SimpleNamespace

import pytest

from agent.swarm_mode import SwarmMode, SwarmTrigger
from hermes_cli.cli_commands_mixin import CLICommandsMixin
from hermes_cli.commands import resolve_command


@pytest.mark.parametrize("name", ["swarm", "zerg"])
def test_local_and_gateway_cli(monkeypatch, name):
    from hermes_cli import gateway_setting_commands, gateway_side

    assert not resolve_command(name).cli_only
    output = []
    monkeypatch.setenv("HERMES_LANGUAGE", "zh")
    monkeypatch.setattr("cli._cprint", output.append)
    mode = SwarmMode()
    cli = SimpleNamespace(agent=SimpleNamespace(_init_swarm_mode=lambda: mode), session_id="s")
    handle = getattr(CLICommandsMixin, f"_handle_{name}_command")
    try:
        handle(cli, f"/{name} on")
        assert mode.level_name() == name and mode.trigger is SwarmTrigger.MANUAL
        handle(cli, f"/{name} status")
        assert mode.trigger is SwarmTrigger.MANUAL
        assert output[-1].strip() == f"蜂群模式：{name.capitalize()} (手动开启)"
        handle(cli, f"/{name} Fix Foo.C")
        assert cli._pending_agent_seed == "Fix Foo.C" and mode.trigger is SwarmTrigger.TASK
        assert output[-1].strip() == f"蜂群模式：{name.capitalize()} (仅本轮)"
        handle(cli, f"/{name} off")
        assert not mode.is_active
        assert output[-1].strip() == "蜂群模式：已关闭"
        cli._pending_agent_seed = None

        def call(method, **params):
            assert method == "slash.exec" and params == {"session_id": "s", "command": f"{name} Fix Foo.C"}
            return {"type": "send", "message": "Fix Foo.C"}

        monkeypatch.setattr(gateway_side, "connection_for", lambda _: SimpleNamespace(call=call))
        assert gateway_setting_commands.run(cli, name, f"/{name} Fix Foo.C")
        assert cli._pending_agent_seed == "Fix Foo.C"
    finally:
        mode.exit()
