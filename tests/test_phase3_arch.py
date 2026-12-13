"""阶段 3 架构解耦与模块重构回归测试。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from companion.core.turn import clean_reply
from companion.markdown_utils import (
    extract_section,
    extract_section_lines,
    parse_markdown_sections,
    render_markdown_sections,
)
from companion.memory.events import Actor, Event, EventLog
from companion.memory.index import Fact, MemoryIndex
from companion.memory.layout import MemoryLayout, init_memory
from companion.models.agy_backend import AgyBackend
from companion.models.codex_app_server import (
    INSTRUCTIONS,
    CodexAppServerBackend,
    RateLimits,
    parse_rate_limits,
    render_prompt,
)
from companion.models.protocol import (
    INSTRUCTIONS as PROTO_INSTRUCTIONS,
)
from companion.models.protocol import (
    RateLimits as PROTO_RATE_LIMITS,
)
from companion.models.protocol import (
    parse_rate_limits as proto_parse_rate_limits,
)
from companion.models.protocol import (
    render_prompt as proto_render_prompt,
)
from companion.models.stdio_rpc import StdioJsonRpcProcess
from companion.skills.base import SkillContext
from companion.skills.tasks import TaskBook
from companion.trpg.helpers import parse_json_object


def test_subscription_backends_share_stdio_rpc_and_protocol() -> None:
    assert issubclass(CodexAppServerBackend, StdioJsonRpcProcess)
    assert issubclass(AgyBackend, StdioJsonRpcProcess)
    assert INSTRUCTIONS is PROTO_INSTRUCTIONS
    assert RateLimits is PROTO_RATE_LIMITS
    assert parse_rate_limits is proto_parse_rate_limits
    assert render_prompt is proto_render_prompt


def test_task_book_runtime_tracks_agy_session_updates(tmp_path: Path) -> None:
    book = TaskBook(tmp_path / "tasks.json")
    ctx = SkillContext("qq", "private:1", "p1", True, True)
    tid = book.create("background_tasks", "任务", "整理", ctx)
    book.update(tid, state="running")

    book.runtime(tid, "session/update", {"sessionId": "s-1", "sessionUpdate": "tool_call"})
    row = book.get(tid, ctx)
    assert row["progress"] == "执行工具中"
    assert row["runtime"]["thread_id"] == "s-1"

    book.runtime(
        tid,
        "session/update",
        {"sessionId": "s-1", "sessionUpdate": "tool_call_update", "status": "completed"},
    )
    row = book.get(tid, ctx)
    assert row["progress"] == "生成中"
    assert row["steps"] == 1


def test_memory_layer_accepts_injected_visibility_filters(tmp_path: Path) -> None:
    layout = MemoryLayout(tmp_path / "mem")
    init_memory(layout, persona_name="测试")

    log = EventLog(layout.events_dir, event_filter=lambda e: "secret" not in e.content)
    actor = Actor(platform="qq", platform_id="1", person_id="p1")
    log.append(Event(body="qq", channel="group:1", kind="message", actor=actor, content="hello"))
    log.append(
        Event(body="qq", channel="group:1", kind="message", actor=actor, content="secret note")
    )
    public = list(log.iter_events())
    assert [e.content for e in public] == ["hello"]
    assert len(list(log.iter_events(include_private=True))) == 2

    idx = MemoryIndex(layout, memory_filter=lambda r: "隐藏" not in r.statement)
    try:
        now = datetime.now(UTC)
        idx.add_fact(Fact(subject="p1", predicate="note", statement="公开事实", valid_from=now))
        idx.add_fact(Fact(subject="p1", predicate="note", statement="隐藏事实", valid_from=now))
        assert [f.statement for f in idx.current_facts(subject="p1")] == ["公开事实"]
    finally:
        idx.close()


def test_clean_reply_unified_pipeline() -> None:
    moods: list[str] = []

    def take_mood(s: str) -> str:
        moods.append(s)
        return s.replace("【心情：开心｜测试】", "")

    cleaned = clean_reply(
        "嗯（图片编号：abc123）【心情：开心｜测试】【表情：笑】【语音：晚上好】",
        strip_markers=lambda s: s,
        take_mood=take_mood,
        strip_image_ref=True,
        merge_voice=True,
    )
    assert cleaned.text == "嗯 晚上好"
    assert cleaned.wanted_sticker == "笑"
    assert cleaned.actions.voice == "晚上好"
    assert not cleaned.silent

    silent = clean_reply(
        "不用回复【不回复】【表情：笑】【戳一戳】",
        strip_markers=lambda s: s,
        take_mood=lambda s: s,
        clear_on_silent=True,
    )
    assert silent.silent is True
    assert silent.text == ""
    assert silent.wanted_sticker is None
    assert silent.actions.poke is True


def test_markdown_utils_and_trpg_json_parser() -> None:
    md = "## 读书与品味\n\n- 喜欢汪曾祺\n- 喜欢博尔赫斯\n\n## 穿搭与随身物\n\n- 浅色长裙\n"
    assert extract_section(md, "穿搭") == "- 浅色长裙"
    assert extract_section_lines(md, exact_title="## 读书与品味") == [
        "",
        "- 喜欢汪曾祺",
        "- 喜欢博尔赫斯",
        "",
    ]
    parsed = parse_markdown_sections(md)
    assert parsed == {"读书与品味": ["喜欢汪曾祺", "喜欢博尔赫斯"], "穿搭与随身物": ["浅色长裙"]}
    assert parse_markdown_sections(render_markdown_sections(parsed)) == parsed

    assert parse_json_object('```json\n{"action_id": "a1"}\n```') == {"action_id": "a1"}
    assert parse_json_object('{"ok": true}') == {"ok": True}
    with pytest.raises(ValueError):
        parse_json_object("[1, 2, 3]")
