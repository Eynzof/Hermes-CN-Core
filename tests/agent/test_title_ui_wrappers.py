"""Regression tests for stripping Desktop UI workspace/image wrappers in title_generator (P-236)."""

from __future__ import annotations

import pytest

from agent.title_generator import (
    apply_instant_title,
    auto_title_session,
    build_title_input,
    derive_title,
    generate_title,
    is_titleable_user_message,
    maybe_auto_title,
    strip_control_wrappers,
    wait_for_title_upgrades,
)
from persistence.conversation.sessions import TitleSource
from tests.fakes.fake_llm_provider import Error, Text
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import storage_handle


WORKSPACE_BLOCK = (
    "[Hermes UI Workspace]\n"
    "workspace=/Users/demo/project\n"
    "instruction=Use this workspace as the working directory for file operations.\n"
    "Keep relative paths rooted here.\n"
    "[/Hermes UI Workspace]"
)

IMAGE_BLOCK = (
    "[Hermes UI Image]\n"
    "name=error-shot.png\n"
    "description:\n"
    "A terminal screenshot showing a 502 gateway timeout error.\n"
    "[/Hermes UI Image]"
)

IMAGE_HINT = "[If you need a closer look, use vision_analyze with image_url: /workspace/error-shot.png]"


class TestUiMetadataBlockStripping:
    def test_workspace_block_is_stripped_from_stage1_and_stage2(self, fake_llm):
        msg = f"{WORKSPACE_BLOCK}\n\n帮我排查登录接口 502 超时问题"

        assert strip_control_wrappers(msg) == "帮我排查登录接口 502 超时问题"
        assert build_title_input(msg) == "帮我排查登录接口 502 超时问题"
        assert derive_title(msg) == "帮我排查登录接口 502 超时问题"
        assert is_titleable_user_message(msg) is True

        fake_llm.push_aux(Text('{"title": "排查登录接口 502 超时"}'))
        assert generate_title(msg) == "排查登录接口 502 超时"
        sent = fake_llm.aux_requests()[0]["messages"][1]["content"]
        assert sent == "帮我排查登录接口 502 超时问题"
        assert "[Hermes UI Workspace]" not in sent

    def test_two_workspace_sessions_when_stage2_fails_never_persist_literal_marker(
        self, tmp_path, fake_llm
    ):
        db = storage_handle(tmp_path)
        seed_session(db, "sess-1", "gui")
        seed_session(db, "sess-2", "gui")

        msg1 = f"{WORKSPACE_BLOCK}\n\n重构数据库连接池"
        msg2 = f"{WORKSPACE_BLOCK}\n\n修复构建脚本权限"

        assert apply_instant_title(db, "sess-1", msg1, persistence=db) == "重构数据库连接池"
        assert apply_instant_title(db, "sess-2", msg2, persistence=db) == "修复构建脚本权限"

        fake_llm.push_aux(Error(504, "title timeout"), Error(504, "title timeout"))
        auto_title_session(db, "sess-1", msg1, persistence=db)
        auto_title_session(db, "sess-2", msg2, persistence=db)

        assert db.sessions.get_title("sess-1") == "重构数据库连接池"
        assert db.sessions.get_title("sess-2") == "修复构建脚本权限"
        assert db.sessions.get_title_source("sess-1") is TitleSource.DERIVED
        assert db.sessions.get_title_source("sess-2") is TitleSource.DERIVED

    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            (f"{WORKSPACE_BLOCK}\n\n{IMAGE_BLOCK}\n{IMAGE_HINT}\n\n分析这张截图里的报错", "分析这张截图里的报错"),
            (f"看看这个布局哪里偏了\n\n{IMAGE_BLOCK}\n{IMAGE_HINT}", "看看这个布局哪里偏了"),
            (f"{IMAGE_BLOCK}\n\n{IMAGE_BLOCK}\n\n对比两张图的差异", "对比两张图的差异"),
            ("[Hermes UI Workspace]\nworkspace=/proj\ninstruction=Keep rooted.\n\n修复端口冲突", "修复端口冲突"),
            ("[Hermes UI Workspace] #2\n\n排查缓存穿透", "排查缓存穿透"),
            (f"{WORKSPACE_BLOCK}\n\n<system-reminder>internal</system-reminder>\n修复内存泄漏", "修复内存泄漏"),
            # Mid-sentence prose mentioning the literal marker is real user text and stays intact.
            ("帮我修复 [Hermes UI Workspace] 标题落盘异常", "帮我修复 [Hermes UI Workspace] 标题落盘异常"),
            ("Explain [Hermes UI Workspace] tag", "Explain [Hermes UI Workspace] tag"),
        ],
    )
    def test_combined_and_edge_ui_blocks_keep_real_user_prose(self, message, expected):
        assert build_title_input(message) == expected
        assert derive_title(message) == expected
        assert is_titleable_user_message(message) is True

    @pytest.mark.parametrize(
        "message",
        [
            WORKSPACE_BLOCK,
            f"{WORKSPACE_BLOCK}\n   \n",
            "[Hermes UI Workspace]",
            "[Hermes UI Workspace] #2",
            "[Hermes UI Workspace]\nworkspace=/proj\ninstruction=truncated without close",
            IMAGE_BLOCK,
            f"{IMAGE_BLOCK}\n{IMAGE_HINT}",
            f"{WORKSPACE_BLOCK}\n\n{IMAGE_BLOCK}\n{IMAGE_HINT}",
            "[Hermes UI Image]\nname=shot.png\ndescription:\ntruncated image block without close",
            f"{WORKSPACE_BLOCK}\n\n@file:/workspace/report.pdf",
        ],
        ids=[
            "workspace-only",
            "workspace-whitespace",
            "bare-workspace-marker",
            "workspace-dedupe-suffix",
            "unclosed-workspace",
            "image-only",
            "image-with-hint",
            "workspace-and-image-only",
            "unclosed-image",
            "workspace-and-manual-attachment",
        ],
    )
    def test_wrapper_only_messages_never_title_with_literal_markers(self, tmp_path, message):
        db = storage_handle(tmp_path)
        seed_session(db, "sess-empty", "gui")

        assert strip_control_wrappers(message) == "" or message.endswith("@file:/workspace/report.pdf")
        assert is_titleable_user_message(message) is False
        assert derive_title(message) is None
        assert apply_instant_title(db, "sess-empty", message, persistence=db) is None
        assert generate_title(message) is None
        assert db.sessions.get_title("sess-empty") is None

    def test_second_turn_titles_session_after_pure_image_workspace_opener(self, tmp_path, fake_llm):
        db = storage_handle(tmp_path)
        seed_session(db, "sess-img-first", "gui")
        first = f"{WORKSPACE_BLOCK}\n\n{IMAGE_BLOCK}"
        second = f"{WORKSPACE_BLOCK}\n\n帮我把按钮颜色改成蓝色"

        assert maybe_auto_title(db, "sess-img-first", first, [{"role": "user", "content": first}], persistence=db) is None
        assert db.sessions.get_title("sess-img-first") is None

        fake_llm.push_aux(Text('{"title": "修改按钮颜色为蓝色"}'))
        upgrade = maybe_auto_title(
            db,
            "sess-img-first",
            second,
            [
                {"role": "user", "content": first},
                {"role": "assistant", "content": "看到了截图"},
                {"role": "user", "content": second},
            ],
            persistence=db,
        )
        assert upgrade is not None
        wait_for_title_upgrades(10)
        assert db.sessions.get_title("sess-img-first") == "修改按钮颜色为蓝色"

    def test_workspace_wrapped_paste_ref_uses_title_preview(self):
        msg = f"{WORKSPACE_BLOCK}\n\n@file:/workspace/pasted_content.txt"
        assert build_title_input(msg, "季度数据库迁移事故复盘") == "季度数据库迁移事故复盘"
        assert derive_title(msg, "季度数据库迁移事故复盘") == "季度数据库迁移事故复盘"

    def test_workspace_wrapped_paste_ref_persists_instant_and_auto_title_via_title_preview(
        self, tmp_path, fake_llm,
    ):
        """P2-1: apply_instant_title and maybe_auto_title pass title_preview through
        is_titleable_user_message so workspace-wrapped paste refs still title properly."""
        db = storage_handle(tmp_path)
        seed_session(db, "sess-paste-instant", "gui")
        seed_session(db, "sess-paste-auto", "gui")
        msg = f"{WORKSPACE_BLOCK}\n\n@file:/workspace/pasted_content.txt"
        preview = "季度数据库迁移事故复盘"

        assert is_titleable_user_message(msg) is False
        assert is_titleable_user_message(msg, preview) is True
        assert apply_instant_title(db, "sess-paste-instant", msg, title_preview=preview, persistence=db) == preview
        assert db.sessions.get_title("sess-paste-instant") == preview
        assert db.sessions.get_title_source("sess-paste-instant") is TitleSource.DERIVED

        fake_llm.push_aux(Text('{"title": "数据库迁移事故复盘"}'))
        upgrade = maybe_auto_title(
            db, "sess-paste-auto", msg, [{"role": "user", "content": msg}],
            title_preview=preview, persistence=db,
        )
        assert upgrade is not None
        wait_for_title_upgrades(10)
        assert db.sessions.get_title("sess-paste-auto") == "数据库迁移事故复盘"

    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            ("帮我修复 [Hermes UI Image] name=foo.png 解析失败", "帮我修复 [Hermes UI Image] name=foo.png 解析失败"),
            ("[Hermes UI Image]\nname=shot.png\ndescription:\nA screenshot\n\n请帮我修复这个 502 报错", "请帮我修复这个 502 报错"),
            ("帮我排查 [Hermes UI Workspace] 和 [/Hermes UI Workspace] 剥离问题", "帮我排查 [Hermes UI Workspace] 和 [/Hermes UI Workspace] 剥离问题"),
        ],
        ids=["mid-sentence-image-marker", "unclosed-image-paragraph-before-prose", "mid-sentence-workspace-pair"],
    )
    def test_mid_sentence_markers_and_unclosed_image_paragraph_preserve_user_prose(self, message, expected):
        """P1-2: mid-sentence tag mentions and user prose after a blank line stay intact."""
        assert strip_control_wrappers(message) == expected
        assert build_title_input(message) == expected
        derived = derive_title(message)
        assert derived is not None
        assert derived == expected or expected.startswith(derived.rstrip("…"))
        assert is_titleable_user_message(message) is True

    @pytest.mark.parametrize(
        "payload",
        [
            "[Hermes UI Workspace]a[/Hermes UI Workspace] " + "[Hermes UI Workspace] " * 5000 + "hello",
            "[Hermes UI Image]a[/Hermes UI Image] " + "[Hermes UI Image] " * 5000 + "hello",
            "[Hermes UI Workspace]\n" * 5000 + "hello",
            "[Hermes UI Workspace]\n\n" * 5000 + "hello",
        ],
        ids=[
            "workspace-5000-unclosed",
            "image-5000-unclosed",
            "workspace-5000-lines",
            "workspace-5000-paragraphs",
        ],
    )
    def test_repeated_unclosed_ui_markers_run_in_linear_time(self, payload):
        """P1-1 / P2-R2: adversarial repeated unclosed markers must strip in strictly O(N) (< 50ms)."""
        import time

        start = time.perf_counter()
        result = strip_control_wrappers(payload)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        assert elapsed_ms < 50.0, f"strip_control_wrappers took {elapsed_ms:.1f}ms (expected < 50ms)"
        if payload.endswith("\n\nhello"):
            assert result == "hello"

    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            (
                "[Hermes UI Workspace]\nworkspace=/Users/ali/İstanbul\ninstruction=Keep rooted.\n[/Hermes UI Workspace]\n修复构建脚本",
                "修复构建脚本",
            ),
            (
                f"İstanbul haritası\n\n{IMAGE_BLOCK}\n{IMAGE_HINT}",
                "İstanbul haritası",
            ),
            (
                f"İstanbul haritası\n\n{IMAGE_BLOCK}",
                "İstanbul haritası",
            ),
            (
                "[Hermes UI Workspace]\nworkspace=/Users/ali/İstanbul\n\n排查 İstatistik 接口",
                "排查 İstatistik 接口",
            ),
        ],
        ids=[
            "workspace-unicode-dotted-I-path",
            "prose-dotted-I-before-image-with-hint",
            "prose-dotted-I-before-image-at-eof",
            "unclosed-workspace-dotted-I-path",
        ],
    )
    def test_unicode_length_expanding_lowercase_keeps_indices_aligned(self, message, expected):
        """P1-R2: characters whose .lower() expands codepoints (e.g. U+0130 'İ') must not raise
        IndexError or shift slice boundaries when stripping UI metadata blocks."""
        assert strip_control_wrappers(message) == expected
        assert build_title_input(message) == expected
        assert derive_title(message) == expected
        assert is_titleable_user_message(message) is True
