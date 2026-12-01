"""阶段 2 回归测试：LocalMcpBridge、原生技能桥接、AGY 生图、自主活动、后台任务与群路由护栏。"""

from __future__ import annotations

import base64
import json
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from companion.config import (
    ActivityConfig,
    Config,
    GroupAgentConfig,
    PathsConfig,
    SubscriptionConfig,
    load_config,
)
from companion.core.companion import Companion
from companion.life.activities import daily_activity_check
from companion.life.core import Life
from companion.memory import EventLog, MemoryIndex, MemoryLayout, init_memory
from companion.models.agy_backend import AgyBackend
from companion.models.agy_mcp import LocalMcpBridge
from companion.models.gateway import ModelGateway, PricedBackend
from companion.models.openai_compat import ChatMessage, ModelError, OpenAICompatClient
from companion.models.runtime import ToolSet
from companion.skills.access import FileAccess
from companion.skills.base import Skill, SkillContext, SkillError, SkillResult, Skills
from companion.skills.group_agent import GroupAgent
from companion.skills.native import NativeSkills
from companion.skills.task_worker import run_background
from companion.skills.tasks import TaskBook
from companion.web import settings
from tests.fakes import FakeEmbedder

FAKE_AGY = str(Path(__file__).with_name("fake_agy_acp.py"))
NOW = datetime(2026, 12, 1, 14, 0, tzinfo=UTC)


def _post_mcp(port: int, payload: dict, token: str | None) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        return client.post(f"http://127.0.0.1:{port}/mcp", json=payload, headers=headers)


def test_local_mcp_bridge_auth_list_and_multimodal_call(tmp_path):
    img = tmp_path / "dot.png"
    img.write_bytes(b"PNGDATA")
    seen_calls: list[tuple[str, dict, str]] = []

    def fake_call(name: str, args: dict, call_id: str) -> dict:
        seen_calls.append((name, args, call_id))
        b64 = base64.b64encode(img.read_bytes()).decode("ascii")
        return {
            "success": True,
            "contentItems": [
                {"type": "inputText", "text": "查到一张图"},
                {"type": "inputImage", "imageUrl": f"data:image/png;base64,{b64}"},
            ],
        }

    spec = {
        "type": "function",
        "name": "baiying_demo",
        "description": "演示工具",
        "inputSchema": {
            "type": "object",
            "properties": {"arg": {"type": "string"}, "content": {"type": "string"}},
            "required": ["arg", "content"],
        },
    }
    bridge = LocalMcpBridge()
    try:
        init_req = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
        assert _post_mcp(bridge.port, init_req, None).status_code == 401
        assert _post_mcp(bridge.port, init_req, "wrong").status_code == 401

        bridge.set_tools(ToolSet([spec], fake_call))
        assert bridge.allowed_acp_tool_names() == {"mcp_baiying_baiying_demo"}

        r_init = _post_mcp(bridge.port, init_req, bridge.token)
        assert r_init.status_code == 200
        assert r_init.json()["result"]["capabilities"] == {"tools": {}}

        r_notif = _post_mcp(
            bridge.port, {"jsonrpc": "2.0", "method": "notifications/initialized"}, bridge.token
        )
        assert r_notif.status_code == 202

        r_list = _post_mcp(
            bridge.port, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, bridge.token
        )
        tools = r_list.json()["result"]["tools"]
        assert len(tools) == 1 and tools[0]["name"] == "baiying_demo"

        r_call = _post_mcp(
            bridge.port,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "baiying_demo",
                    "arguments": {"arg": "x", "content": ""},
                    "_meta": {"progressToken": "p-99"},
                },
            },
            bridge.token,
        )
        res = r_call.json()["result"]
        assert res["isError"] is False
        assert res["content"][0] == {"type": "text", "text": "查到一张图"}
        assert res["content"][1]["type"] == "image"
        assert res["content"][1]["mimeType"] == "image/png"
        assert seen_calls == [("baiying_demo", {"arg": "x", "content": ""}, "p-99")]

        r_bad = _post_mcp(
            bridge.port,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "evil_tool", "arguments": {}},
            },
            bridge.token,
        )
        assert r_bad.json()["result"]["isError"] is True

        r_unk = _post_mcp(
            bridge.port, {"jsonrpc": "2.0", "id": 5, "method": "server/discover"}, bridge.token
        )
        assert r_unk.json()["error"]["code"] == -32601
    finally:
        bridge.close()


class _EchoSkill(Skill):
    name = "echo_test"
    label = "回声"
    markers = {"回声": "【回声：内容】返回带标记的回执"}

    def run(self, marker: str, arg: str, ctx: SkillContext) -> SkillResult:
        del marker, ctx
        return SkillResult(f"回执:{arg}")


def test_agy_native_skills_mcp_round_trip_and_permission_gating(tmp_path, monkeypatch):
    ctx = SkillContext(body="qq", channel="private:1", person_id="p1", private=True, owner=True)
    reg = Skills([_EchoSkill()], Config().skills, tmp_path / "skills.jsonl")
    calls = []
    native = NativeSkills(reg, ctx, lambda c, r: calls.append((c, r)))
    tool_name = native.tools.specs[0]["name"]

    monkeypatch.setenv("FAKE_AGY_CALL_MCP", "1")
    monkeypatch.setenv("FAKE_AGY_MCP_TOOL", tool_name)
    monkeypatch.setenv("FAKE_AGY_MCP_ARG", "星光")

    backend = AgyBackend(command=[sys.executable, FAKE_AGY], workdir=tmp_path, timeout=10.0)
    try:
        res = backend.chat([ChatMessage("user", "试试工具")], tools=native.tools)
        assert "回执:星光" in res.text
        assert len(calls) == 1 and calls[0][0].arg == "星光"
        assert len(native.history) == 2
        assert backend._mcp is not None
        assert backend._mcp.allowed_acp_tool_names() == set()
    finally:
        backend.close()


def test_agy_generate_image_copies_from_brain_and_blocks_outside_uri(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_GEN_IMAGE", "1")
    monkeypatch.setenv("FAKE_AGY_GEMINI_HOME", str(tmp_path))
    monkeypatch.setenv("FAKE_AGY_APP_DIR", "baiying-agy-image")

    backend = AgyBackend(
        command=[sys.executable, FAKE_AGY],
        workdir=tmp_path / "wd",
        app_data_dir="baiying-agy-image",
        gemini_home=tmp_path,
        timeout=10.0,
        enable_native_tools=False,
    )
    try:
        path, revised = backend.generate_image("画一朵小花")
        assert path.is_file() and path.parent == tmp_path / "wd"
        assert path.read_bytes().endswith(b"fake-art")
        assert revised == "画一朵小花"

        monkeypatch.setenv("FAKE_AGY_OUTSIDE_URI", "1")
        b2 = AgyBackend(
            command=[sys.executable, FAKE_AGY],
            workdir=tmp_path / "wd2",
            app_data_dir="baiying-agy-image",
            gemini_home=tmp_path,
            timeout=10.0,
            enable_native_tools=False,
        )
        try:
            with pytest.raises(ModelError, match="没有画出来"):
                b2.generate_image("越界测试")
        finally:
            b2.close()
    finally:
        backend.close()


def test_builtin_and_companion_wire_agy_painter_and_life(tmp_path, monkeypatch):
    fake_exe = tmp_path / "agy.exe"
    fake_exe.write_text("", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        f'[models.subscription]\nprovider = "agy"\nagy_command = "{fake_exe.as_posix()}"\n'
        '[skills.image]\nprovider = "agy"\nbackup_provider = "none"\n',
        encoding="utf-8",
    )
    init_memory(MemoryLayout(tmp_path / "data" / "memory"), "白璎", git=False)
    cfg = load_config(tmp_path)
    c = Companion(cfg, embedder=FakeEmbedder())
    try:
        img_skill = next(s for s in c.skills.all if s.name == "image")
        assert img_skill.enabled() is True
        painter = img_skill._make_painter()  # type: ignore[misc]
        inner = painter._factory("agy")
        assert isinstance(inner, AgyBackend)
        assert inner.app_data_dir == "baiying-agy-image"

        assert c.activities.available is True
        life_b = c.activities._make()  # type: ignore[misc]
        assert isinstance(life_b, AgyBackend)
        assert life_b.app_data_dir == "baiying-agy-life"
        assert (tmp_path / ".gemini" / "baiying-agy-image" / "settings.json").is_file()
        assert (tmp_path / ".gemini" / "baiying-agy-life" / "settings.json").is_file()
    finally:
        c.close()


def test_daily_activity_check_and_life_prepare_without_rate_limits(tmp_path):
    cfg = ActivityConfig(daily_max_without_quota=2, min_gap_minutes=20)
    s0, why = daily_activity_check(None, cfg, NOW)
    assert s0 is not None and why == ""
    s0.count = 2
    s1, why = daily_activity_check(s0, cfg, NOW)
    assert s1 is None and "2 件" in why

    s2, why = daily_activity_check(s0, cfg, NOW + timedelta(days=1))
    assert s2 is not None and s2.count == 0 and why == ""

    layout = MemoryLayout(tmp_path / "memory")
    init_memory(layout, "白璎", git=False)
    index = MemoryIndex(layout)

    class _NoLimitSub:
        name = "subscription"
        sessions = None
        last_rate_limits = None
        native_tools_supported = False
        supports_runtime_hooks = True
        supports_rate_limits = False

        def read_rate_limits(self):
            raise AssertionError("不应调用 read_rate_limits")

    gw = ModelGateway(subscription=_NoLimitSub())  # type: ignore[arg-type]
    full_cfg = Config(paths=PathsConfig(data_dir=tmp_path))
    full_cfg.life.activities.daily_max_without_quota = 1
    full_cfg.life.activities.require_owner_shareable = False
    life = Life(
        config=full_cfg,
        layout=layout,
        index=index,
        gateway=gw,
        log=EventLog(layout.events_dir),
    )
    try:
        prep = life.prepare_activity(NOW, owner_name="主人", owner_ok=True)
        assert prep is not None
        life.activity_done(NOW)
        assert (
            life.prepare_activity(NOW + timedelta(minutes=30), owner_name="主人", owner_ok=True)
            is None
        )
    finally:
        index.close()


def test_task_worker_with_agy_pending_inputs_and_compact_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "FAKE_AGY_REPLIES",
        json.dumps(["正在准备", "【任务完成：已整理】"]),
    )
    cfg = Config(paths=PathsConfig(data_dir=tmp_path))
    cfg.models.subscription.native_tools = False
    book = TaskBook(tmp_path / "tasks.json")
    progress_log: list[str] = []
    orig_progress = book.progress

    def record_progress(tid_: str, text: str, *, step: bool = False) -> None:
        progress_log.append(text)
        orig_progress(tid_, text, step=step)

    monkeypatch.setattr(book, "progress", record_progress)
    ctx = SkillContext(body="qq", channel="private:1", person_id="p1", private=True, owner=True)
    tid = book.create("background_tasks", "任务", "测试任务", ctx)
    ctx.task_id = tid
    ctx.stop_event = threading.Event()
    book.checkpoint(tid, compact_requested=True)
    book.append_input(tid, "补充条件A", ctx)

    def gw_factory():
        sub = AgyBackend(command=[sys.executable, FAKE_AGY], workdir=tmp_path, timeout=10.0)
        return ModelGateway(subscription=sub)

    res = run_background("测试任务", ctx, cfg, book, gw_factory, lambda g: [])
    assert res.ok and "已整理" in res.text
    info = book.get(tid, ctx)
    assert info["checkpoint"]["compact_requested"] is False
    assert info["checkpoint"]["compacted"] is False
    assert any("不支持主动压缩" in p for p in progress_log)
    assert not book.pending_inputs(tid)


def test_group_agent_runtime_guard_and_group_chat_backend_valve(tmp_path, monkeypatch):
    sub = SubscriptionConfig(enabled=True, provider="agy", group_chat_backend="fallback")
    access = FileAccess(Config().skills.files, tmp_path, Path("ws"), lambda: [])
    ga = GroupAgent(
        GroupAgentConfig(enabled=True),
        tmp_path,
        sub,
        access,
        lambda: [],
        tmp_path,
        quota_ok=lambda: True,
    )
    group_ctx = SkillContext(
        body="qq", channel="group:99", person_id="u1", private=False, owner=False
    )
    with pytest.raises(SkillError, match="不允许使用 AGY"):
        ga.run("任务", "整理目录", group_ctx)

    # 验证 group_chat_backend="fallback" 时，群聊走 fallback，私聊走 subscription
    (tmp_path / "config.toml").write_text('[persona]\nname = "白璎"\n', encoding="utf-8")
    settings.save(tmp_path, {"models.subscription.group_chat_backend": "fallback"})
    init_memory(MemoryLayout(tmp_path / "data" / "memory"), "白璎", git=False)
    cfg = load_config(tmp_path)
    cfg.qq.owner_accounts = ["100"]
    assert cfg.models.subscription.group_chat_backend == "fallback"

    monkeypatch.setenv("FAKE_AGY_REPLY", "私聊走订阅")
    sub_b = AgyBackend(command=[sys.executable, FAKE_AGY], workdir=tmp_path, timeout=10.0)
    fb = PricedBackend(
        client=OpenAICompatClient(
            name="fallback",
            base_url="https://api.example.com",
            model="deepseek-flash",
            api_key="sk-test",
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200,
                    json={"choices": [{"message": {"content": "群聊走兜底"}}]},
                )
            ),
        ),
        price_in=0.3,
        price_out=1.2,
    )
    gw = ModelGateway(subscription=sub_b, fallback=fb)
    comp = Companion(cfg, gateway=gw, embedder=FakeEmbedder())
    try:
        comp.people.ensure("qq", "100", "主人")
        comp.people.ensure("qq", "200", "群友")
        r_priv = comp.reply(body="qq", channel="private:100", account="100", text="在吗", now=NOW)
        incoming_grp = comp.ingest.record(
            body="qq",
            channel="group:999",
            kind="message",
            account="200",
            content="白璎在吗",
            ts=NOW,
        )
        assert incoming_grp.actor.person_id is not None
        grp_ctx = SkillContext(
            "qq", "group:999", incoming_grp.actor.person_id, private=False, owner=False, now=NOW
        )
        r_grp = comp.respond(incoming_grp, now=NOW, skill_ctx=grp_ctx)
        assert r_priv.result.backend == "subscription" and r_priv.text == "私聊走订阅"
        assert r_grp.result.backend == "fallback" and r_grp.text == "群聊走兜底"
    finally:
        comp.close()
