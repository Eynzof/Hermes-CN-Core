"""[CN-fork] P-209: observe actual agent reuse and inject drift at the acquisition boundary."""
import json
import runpy

from gateway.session_execution import GatewaySessionAgentMixin
from hermes_constants import get_hermes_home

acquire = GatewaySessionAgentMixin._resolve_turn_agent


def observe(self, *args, **kwargs):
    agent, reused = acquire(self, *args, **kwargs)
    with (get_hermes_home() / "acquired.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps([id(agent), reused, agent.model]) + "\n")
    if "DRIFT_TEST" in self._ctx.message:
        agent.model = "unselected"
    return agent, reused


GatewaySessionAgentMixin._resolve_turn_agent = observe
runpy.run_module("gateway.run", run_name="__main__")
