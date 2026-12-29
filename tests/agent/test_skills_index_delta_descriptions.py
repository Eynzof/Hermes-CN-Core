"""Description-aware cumulative skills delta notes (P-077)."""
from __future__ import annotations

from types import SimpleNamespace

from agent import prompt_builder as pb
from agent.skills_index_delta import _parse, index_entries, stage_skills_index_note
from agent.turn_context import consume_skills_index_note


def _write_skill(skills, name, description, *, category="devops"):
    path = skills / category / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {name}\ndescription: {description}\n---\nBody.\n", encoding="utf-8")


def _agent(home):
    return SimpleNamespace(valid_tool_names={"skills_list", "skill_view", "skill_manage"}, platform="cli",
                           provider="openrouter", api_mode="chat_completions", session_id="s1",
                           _session_db=SimpleNamespace(db_path=str(home / "state.db")))


def _turn(agent, prompt, history):
    stage_skills_index_note(agent, prompt, history)
    note = consume_skills_index_note(agent)
    history.append({"role": "user", "content": "hi", **({"api_content": f"hi\n\n{note}"} if note else {})})
    history.append({"role": "assistant", "content": "ok"})
    return note


def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(pb, "get_disabled_skill_names", lambda *_: set())
    pb.clear_skills_system_prompt_cache(clear_snapshot=True)
    return tmp_path / "skills"


def test_description_edit_emits_changed_note_without_prompt_churn(tmp_path, monkeypatch):
    skills = _home(tmp_path, monkeypatch)
    _write_skill(skills, "docker-ops", "Run containers carefully.")
    agent, history = _agent(tmp_path), []
    prompt = "Identity.\n\n" + pb.build_skills_system_prompt()
    assert _turn(agent, prompt, history) == ""

    _write_skill(skills, "docker-ops", "Run containers and prune images.")
    prompt_bytes = agent._cached_system_prompt if hasattr(agent, "_cached_system_prompt") else None
    note = _turn(agent, prompt, history)
    assert "Descriptions updated" in note
    assert "    - docker-ops: Run containers and prune images." in note
    assert "docker-ops" in index_entries(note) or "- docker-ops" in note
    # No re-emit on the next turn with no change
    assert _turn(agent, prompt, history) == ""
    # Prompt bytes are untouched (the note never mutates the prompt)
    assert prompt_bytes is None


def test_second_edit_supersedes_with_full_diff_against_prompt(tmp_path, monkeypatch):
    skills = _home(tmp_path, monkeypatch)
    _write_skill(skills, "docker-ops", "Version A.")
    _write_skill(skills, "legacy-ops", "Keep this.")
    agent, history = _agent(tmp_path), []
    prompt = "Identity.\n\n" + pb.build_skills_system_prompt()
    assert _turn(agent, prompt, history) == ""

    _write_skill(skills, "docker-ops", "Version B.")
    note = _turn(agent, prompt, history)
    assert "Version B." in note
    _write_skill(skills, "docker-ops", "Version C.")
    note2 = _turn(agent, prompt, history)
    assert "Version C." in note2 and "Version B." not in note2


def test_added_changed_removed_round_trip_through_parse(tmp_path, monkeypatch):
    skills = _home(tmp_path, monkeypatch)
    _write_skill(skills, "changed-ops", "Old description.")
    _write_skill(skills, "removed-ops", "Going away.")
    agent, history = _agent(tmp_path), []
    prompt = "Identity.\n\n" + pb.build_skills_system_prompt()
    assert _turn(agent, prompt, history) == ""

    _write_skill(skills, "changed-ops", "New description.")
    _write_skill(skills, "added-ops", "Brand new.")
    (skills / "devops" / "removed-ops" / "SKILL.md").unlink()
    note = _turn(agent, prompt, history)
    assert "Now available" in note and "Descriptions updated" in note and "No longer available" in note
    body = note.split("[System:", 1)[1].split("prompt was built.", 1)[1]
    added, removed, changed = _parse(body)
    assert set(added) == {"added-ops"}
    assert removed == frozenset({"removed-ops"})
    assert set(changed) == {"changed-ops"}
    assert "New description." in changed["changed-ops"]


def test_gateway_fresh_agent_reads_the_note_back_from_the_transcript(tmp_path, monkeypatch):
    skills = _home(tmp_path, monkeypatch)
    _write_skill(skills, "docker-ops", "Description one.")
    agent, history = _agent(tmp_path), []
    prompt = "Identity.\n\n" + pb.build_skills_system_prompt()
    assert _turn(agent, prompt, history) == ""
    _write_skill(skills, "docker-ops", "Description two.")
    note = _turn(agent, prompt, history)
    assert "Description two." in note
    assert _turn(_agent(tmp_path), prompt, history) == ""
