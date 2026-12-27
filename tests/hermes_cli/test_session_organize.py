"""Behavior-contract tests for P-199: POST /api/sessions/organize."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from hermes_cli.session_organize import (
    MAX_NEW_FOLDERS,
    MAX_ORGANIZE_SESSIONS,
    OrganizeFolderInput,
    OrganizeModelUnavailableError,
    OrganizeSessionInput,
    SessionOrganizeRequest,
    build_organize_user_payload,
    extract_json_object,
    normalize_organize_input,
    plan_session_organize,
    sanitize_organize_plan,
)
from hermes_cli.web_routers.sessions import manage_router


def _fake_response(content: str, model: str = "fast-test-model"):
    return SimpleNamespace(
        model=model,
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
    )


def test_normalize_caps_sessions_and_truncates_fields():
    req = SessionOrganizeRequest(
        folders=[
            OrganizeFolderInput(id="f1", name="  Release, Ops  ", description="x" * 500),
            OrganizeFolderInput(id="f1", name="Duplicate ID"),
            OrganizeFolderInput(id="", name="Empty ID"),
        ],
        sessions=[
            OrganizeSessionInput(
                id=f"s-{i}",
                title=f"Title {i} " + ("a" * 300),
                preview="p" * 400,
                cwd="/tmp/" + ("b" * 300),
            )
            for i in range(MAX_ORGANIZE_SESSIONS + 15)
        ],
        locale="zh-CN",
    )

    norm = normalize_organize_input(req)
    assert len(norm.folders) == 1
    assert norm.folders[0].name == "Release Ops"
    assert len(norm.folders[0].description) <= 300
    assert len(norm.sessions) == MAX_ORGANIZE_SESSIONS
    assert len(norm.sessions[0].title) <= 200
    assert len(norm.sessions[0].preview) <= 240
    assert len(norm.sessions[0].cwd) <= 240

    payload = json.loads(build_organize_user_payload(norm))
    assert payload["locale"] == "zh-CN"
    assert len(payload["sessions"]) == MAX_ORGANIZE_SESSIONS
    assert payload["folders"] == [
        {"id": "f1", "name": "Release Ops", "description": norm.folders[0].description}
    ]


def test_extract_json_object_handles_raw_fenced_and_prose_wrapped():
    assert extract_json_object('{"new_folders":[],"moves":[]}') == {"new_folders": [], "moves": []}
    assert extract_json_object('```json\n{"new_folders":[],"moves":[]}\n```') == {
        "new_folders": [],
        "moves": [],
    }
    assert extract_json_object('Here is the plan:\n{"new_folders":[],"moves":[]}\nDone.') == {
        "new_folders": [],
        "moves": [],
    }
    assert extract_json_object("not json at all") is None


def test_sanitize_rejects_hallucinated_ids_dedupes_and_prunes_unused_folders():
    req = SessionOrganizeRequest(
        folders=[OrganizeFolderInput(id="fld_arch", name="桌面端架构")],
        sessions=[
            OrganizeSessionInput(id="s1", title="重构侧边栏"),
            OrganizeSessionInput(id="s2", title="Codex 6.3 评测"),
            OrganizeSessionInput(id="s3", title="Opus 5.6 对比"),
            OrganizeSessionInput(id="s4", title="归入已有名称碰撞"),
        ],
    )
    norm = normalize_organize_input(req)
    raw = json.dumps(
        {
            "new_folders": [
                {"name": "模型评测", "description": "模型对比与配置"},
                {"name": "空文件夹", "description": "没有对话会被丢弃"},
                {"name": "桌面端架构", "description": "与已有重名应折叠到已有"},
                {"name": "模型评测", "description": "重复新文件夹"},
            ]
            + [{"name": f"多余分组 {i}", "description": ""} for i in range(20)],
            "moves": [
                {"session_id": "s1", "folder_id": "fld_arch", "new_folder_name": None},
                # Duplicate session_id must be ignored
                {"session_id": "s1", "folder_id": None, "new_folder_name": "模型评测"},
                # Hallucinated session_id must be rejected
                {"session_id": "s-ghost", "folder_id": "fld_arch", "new_folder_name": None},
                # Hallucinated folder_id must be rejected
                {"session_id": "s2", "folder_id": "fld_nonexistent", "new_folder_name": None},
                # Valid new folder moves
                {"session_id": "s2", "folder_id": None, "new_folder_name": "模型评测"},
                {"session_id": "s3", "folder_id": None, "new_folder_name": "模型评测"},
                # Move referencing existing folder by name maps to its existing folder_id
                {"session_id": "s4", "folder_id": None, "new_folder_name": "桌面端架构"},
            ],
        },
        ensure_ascii=False,
    )

    plan = sanitize_organize_plan(raw, norm)
    assert plan is not None
    assert len(plan["new_folders"]) == 1
    assert plan["new_folders"][0]["name"] == "模型评测"
    assert len(plan["new_folders"]) <= MAX_NEW_FOLDERS
    assert plan["moves"] == [
        {"session_id": "s1", "folder_id": "fld_arch", "new_folder_name": None},
        {"session_id": "s2", "folder_id": None, "new_folder_name": "模型评测"},
        {"session_id": "s3", "folder_id": None, "new_folder_name": "模型评测"},
        {"session_id": "s4", "folder_id": "fld_arch", "new_folder_name": None},
    ]


def test_plan_short_circuits_empty_sessions_without_calling_llm(monkeypatch):
    called = False

    def _boom(**_kwargs):
        nonlocal called
        called = True
        raise AssertionError("should not call LLM")

    monkeypatch.setattr("agent.auxiliary_client.call_llm", _boom)
    result = plan_session_organize(SessionOrganizeRequest(folders=[], sessions=[]))
    assert result == {"new_folders": [], "moves": [], "model": None}
    assert called is False


@pytest.mark.asyncio
async def test_organize_route_precedes_session_id_and_returns_sanitized_plan(monkeypatch):
    captured = {}

    def _fake_call_llm(**kwargs):
        captured.update(kwargs)
        kwargs["route_info"]["model"] = "gemini-fast-aux"
        return _fake_response(
            json.dumps(
                {
                    "new_folders": [{"name": "模型调优", "description": "模型评测与配置"}],
                    "moves": [
                        {"session_id": "s1", "folder_id": "f1", "new_folder_name": None},
                        {"session_id": "s2", "folder_id": None, "new_folder_name": "模型调优"},
                        {"session_id": "s-fake", "folder_id": "f1", "new_folder_name": None},
                    ],
                },
                ensure_ascii=False,
            )
        )

    monkeypatch.setattr("agent.auxiliary_client.call_llm", _fake_call_llm)

    app = FastAPI()
    app.include_router(manage_router)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        resp = await client.post(
            "/api/sessions/organize",
            json={
                "folders": [{"id": "f1", "name": "前端工程"}],
                "sessions": [
                    {"id": "s1", "title": "修复侧边栏样式"},
                    {"id": "s2", "title": "对比 Opus 与 Astra"},
                ],
                "locale": "zh-CN",
            },
        )

    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "new_folders": [{"name": "模型调优", "description": "模型评测与配置"}],
        "moves": [
            {"session_id": "s1", "folder_id": "f1", "new_folder_name": None},
            {"session_id": "s2", "folder_id": None, "new_folder_name": "模型调优"},
        ],
        "model": "gemini-fast-aux",
    }
    assert captured["task"] == "title_generation"
    assert captured["temperature"] == 0.1
    assert captured["timeout"] == 20.0


@pytest.mark.asyncio
async def test_organize_route_maps_missing_model_to_503_and_invalid_json_to_502(monkeypatch):
    app = FastAPI()
    app.include_router(manage_router)

    def _unavailable(*_args, **_kwargs):
        raise OrganizeModelUnavailableError("no active provider")

    monkeypatch.setattr("hermes_cli.web_routers.sessions.plan_session_organize", _unavailable)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        resp_503 = await client.post(
            "/api/sessions/organize",
            json={"folders": [], "sessions": [{"id": "s1", "title": "hello"}]},
        )
    assert resp_503.status_code == 503

    monkeypatch.setattr(
        "hermes_cli.web_routers.sessions.plan_session_organize",
        plan_session_organize,
    )
    monkeypatch.setattr(
        "agent.auxiliary_client.call_llm",
        lambda **_kwargs: _fake_response("Sorry, I cannot comply."),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        resp_502 = await client.post(
            "/api/sessions/organize",
            json={"folders": [], "sessions": [{"id": "s1", "title": "hello"}]},
        )
    assert resp_502.status_code == 502
