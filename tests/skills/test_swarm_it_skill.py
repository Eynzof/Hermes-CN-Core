"""The bundled workflow remains explicitly invocable without changing the stock index."""
from pathlib import Path
import shutil


def test_swarm_skill_is_available_on_demand(tmp_path, monkeypatch):
    from agent.prompt_builder import build_skills_system_prompt, clear_skills_system_prompt_cache
    from agent.skill_commands import build_skill_invocation_message, scan_skill_commands

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    skills = tmp_path / "skills"
    path = Path("autonomous-ai-agents/swarm-it")
    shutil.copytree(Path(__file__).resolve().parents[2] / "skills" / path, skills / path)
    description = scan_skill_commands()["/swarm-it"]["description"]
    assert description.startswith("蜂群") and "swarm it" in description and "zerg it" in description
    message = build_skill_invocation_message("/swarm-it", "Compare A and B")
    assert "delegate_task" in message and "Compare A and B" in message
    for _ in range(2):  # fresh scan and cold-start snapshot
        clear_skills_system_prompt_cache()
        assert "swarm-it" not in build_skills_system_prompt(available_tools={"delegate_task"})
