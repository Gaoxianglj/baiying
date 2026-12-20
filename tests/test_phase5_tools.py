"""阶段 5 工具调用协议与效果优化回归测试。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from companion.config import SkillsConfig, load_config
from companion.core.companion import Companion
from companion.memory import MemoryLayout, init_memory
from companion.models.openai_compat import ChatMessage, OpenAICompatClient
from companion.skills.base import Skill, SkillContext, SkillResult, Skills
from companion.skills.native import NativeSkills, tool_name_for_marker
from companion.skills.tasks import TaskBook, TaskControl
from tests.fakes import FakeEmbedder, scripted_gateway


class _MultiMarkerSkill(Skill):
    name = "multi"
    label = "综合测试"
    takes_block = True
    markers = {
        "搜索": "【搜索：关键词】联网搜索",
        "约定": "【约定：时间｜内容｜方式】登记约定",
        "画": "【画：描述｜参考：图｜存到：路径】画一张图",
        "写文件": "【写文件：路径】写正文",
        "检定": "【检定：目标｜难度｜奖惩｜技能】CoC 检定",
    }

    def __init__(self) -> None:
        self.received: list[tuple[str, str]] = []

    def run(self, marker: str, arg: str, ctx: SkillContext) -> SkillResult:
        del ctx
        self.received.append((marker, arg))
        return SkillResult(f"{marker}:{arg}")


def test_semantic_tool_names_typed_schemas_and_legacy_compat() -> None:
    ctx = SkillContext("qq", "private:1", "p1", True, True)
    skill = _MultiMarkerSkill()
    reg = Skills([skill], SkillsConfig())
    bridge = NativeSkills(reg, ctx, lambda *_: None)

    names = {s["name"] for s in bridge.tools.specs}
    assert names == {"search_web", "create_promise", "draw_image", "write_file", "coc_check"}
    assert tool_name_for_marker("自定义测试标记").startswith("baiying_")

    # 结构化参数正常映射
    assert bridge.call("search_web", {"query": "桂花乌龙"}, "c1")["success"] is True
    assert (
        bridge.call(
            "create_promise",
            {"schedule": "每天 08:00", "content": "喝水", "mode": "行动+静默"},
            "c2",
        )["success"]
        is True
    )
    assert (
        bridge.call(
            "draw_image",
            {"prompt": "月下白猫", "reference": "ab12cd34", "save_to": "画册/猫"},
            "c3",
        )["success"]
        is True
    )
    res_write = bridge.call("write_file", {"path": "note.txt", "content": "正文"}, "c4")
    assert res_write["success"] is True
    assert (
        bridge.call(
            "coc_check",
            {"target": "60", "difficulty": "困难", "bonus": 1, "skill": "侦查"},
            "c5",
        )["success"]
        is True
    )
    assert skill.received == [
        ("搜索", "桂花乌龙"),
        ("约定", "每天 08:00｜喝水｜行动+静默"),
        ("画", "月下白猫｜参考：ab12cd34｜存到：画册/猫"),
        ("写文件", "note.txt｜正文"),
        ("检定", "60｜困难｜奖1｜侦查"),
    ]

    # 兼容旧版 {"arg", "content"}
    assert bridge.call("search_web", {"arg": "旧格式", "content": ""}, "c6")["success"] is True
    assert skill.received[-1] == ("搜索", "旧格式")

    # 拒绝未知字段和非法类型
    assert bridge.call("search_web", {"unknown": "x"}, "c7")["success"] is False
    assert bridge.call("search_web", {"arg": {"bad": 1}}, "c8")["success"] is False


def test_native_prompt_eliminates_duplication_and_dynamic_gating(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text("", encoding="utf-8")
    cfg = load_config(tmp_path, environ={})
    init_memory(MemoryLayout(cfg.memory_dir), "白璎", git=False)
    gw, _ = scripted_gateway(lambda msgs, jm: "嗯")
    with Companion(cfg, gateway=gw, embedder=FakeEmbedder()) as c:
        ctx = SkillContext("qq", "group:100", "p1", False, False)
        full_prompt, _ = c.skills.prompt_parts(ctx, native_tools=False)
        native_prompt, _ = c.skills.prompt_parts(ctx, native_tools=True)
        assert len(native_prompt) < len(full_prompt) * 0.30
        assert "roll_dice(掷骰)" not in native_prompt  # 当前群没有活跃团
        assert "export_file(转存文件)" in native_prompt
        assert "read_pdf_pages(读页)" in native_prompt
        assert "【转存文件：" not in native_prompt

        # 无后台任务时，TaskControl 不输出空状态废话，也不暴露继续/停止/追加/压缩工具
        control = next(s for s in c.skills.all if isinstance(s, TaskControl))
        assert control.context(ctx) == ""
        assert "继续任务" not in control.markers_for(ctx)
        assert "停止任务" not in control.markers_for(ctx)
        assert "任务状态" in control.markers_for(ctx)

        # 无跑团时 Trpg.context 返回空串
        trpg_skill = next(s for s in c.skills.all if s.name == "trpg")
        assert trpg_skill.context(ctx) == ""


def test_skill_priority_beats_registration_order(tmp_path: Path) -> None:
    class _OverrideTask(Skill):
        name = "override_task"
        label = "覆盖任务"
        priority = 0
        markers = {"任务": "覆盖版"}

        def run(self, marker: str, arg: str, ctx: SkillContext) -> SkillResult:
            del marker, ctx
            return SkillResult("override:" + arg)

    book = TaskBook(tmp_path / "tasks.json")
    control = TaskControl(book, lambda *_: SkillResult("bg"), lambda *_: SkillResult("resume"))
    # 即使 TaskControl 排在后面，priority=-10 仍让高优先级技能胜出
    reg = Skills([_OverrideTask(), control], SkillsConfig())
    ctx = SkillContext("qq", "group:1", "p1", False, False)
    found = reg.find("【任务：测试】", ctx)
    assert found is not None and found[1].name == "override_task"


def test_openai_compat_native_tools_loop_and_graceful_fallback() -> None:
    calls: list[dict] = []

    def tool_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append(body)
        if len(calls) == 1:
            assert "tools" in body and body["tools"][0]["function"]["name"] == "search_web"
            return httpx.Response(
                200,
                json={
                    "model": "deepseek-chat",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "search_web",
                                            "arguments": '{"query": "立冬"}',
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                },
            )
        assert body["messages"][-1]["role"] == "tool"
        assert "立冬" in body["messages"][-1]["content"]
        return httpx.Response(
            200,
            json={
                "model": "deepseek-chat",
                "choices": [{"message": {"role": "assistant", "content": "查到了，今天立冬。"}}],
                "usage": {"prompt_tokens": 150, "completion_tokens": 15},
            },
        )

    skill = _MultiMarkerSkill()
    ctx = SkillContext("qq", "private:1", "p1", True, True)
    bridge = NativeSkills(Skills([skill], SkillsConfig()), ctx, lambda *_: None)
    client = OpenAICompatClient(
        name="fallback",
        base_url="https://api.example.com/v1",
        model="deepseek-chat",
        api_key="k",
        transport=httpx.MockTransport(tool_handler),
    )
    try:
        res = client.chat([ChatMessage("user", "查立冬")], tools=bridge.tools)
        assert res.text == "查到了，今天立冬。"
        assert res.input_tokens == 250 and res.output_tokens == 35
        assert skill.received == [("搜索", "立冬")]
    finally:
        client.close()

    # 端点不支持 tools 返回 400 时，自动降级为无 tools 请求且记住状态
    fb_calls: list[dict] = []

    def unsupported_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        fb_calls.append(body)
        if "tools" in body:
            return httpx.Response(400, text="This model does not support tools")
        return httpx.Response(
            200,
            json={"model": "compat", "choices": [{"message": {"content": "降级成功"}}]},
        )

    client2 = OpenAICompatClient(
        name="fallback",
        base_url="https://api.example.com/v1",
        model="compat",
        api_key="k",
        transport=httpx.MockTransport(unsupported_handler),
    )
    try:
        r1 = client2.chat([ChatMessage("user", "hi")], tools=bridge.tools)
        r2 = client2.chat([ChatMessage("user", "hi2")], tools=bridge.tools)
        assert r1.text == "降级成功" and r2.text == "降级成功"
        assert len(fb_calls) == 3  # 首次带 tools 400 + 自动重试无 tools + 第二次直接跳过 tools
        assert "tools" not in fb_calls[2]
    finally:
        client2.close()


def test_turn_runner_nudge_preserves_assistant_turn_and_cleans_native_temp(tmp_path: Path) -> None:
    tmp_img = tmp_path / "temp_view.png"
    tmp_img.write_bytes(b"PNG")

    class _TempSkill(Skill):
        name = "temp_tool"
        label = "临时图"
        markers = {"测试图": "【测试图：参数】返回临时图"}

        def run(self, marker: str, arg: str, ctx: SkillContext) -> SkillResult:
            del marker, arg, ctx
            return SkillResult("看完了", view=[tmp_img], temporary=True)

    seen_requests: list[list[ChatMessage]] = []

    def brain(msgs: list[ChatMessage], json_mode: bool) -> str:
        del json_mode
        seen_requests.append(list(msgs))
        if len(seen_requests) == 1:
            return "我先查一下这是什么意思"
        return "查完啦，原来是这样。"

    (tmp_path / "config.toml").write_text(
        "[models.subscription]\nenabled = false\nnative_tools = false\n",
        encoding="utf-8",
    )
    cfg = load_config(tmp_path, environ={})
    init_memory(MemoryLayout(cfg.memory_dir), "白璎", git=False)
    gw, _ = scripted_gateway(brain)

    class _FakeSearch(Skill):
        name = "search"
        label = "搜索"
        markers = {"搜索": "【搜索：词】"}

        def run(self, marker: str, arg: str, ctx: SkillContext) -> SkillResult:
            del marker, arg, ctx
            return SkillResult("结果")

    with Companion(
        cfg, gateway=gw, embedder=FakeEmbedder(), skills=[_FakeSearch(), _TempSkill()]
    ) as c:
        r = c.reply(body="cli", channel="cli:1", account="u1", text="这是什么梗")
        assert r.text == "查完啦，原来是这样。"
        assert len(seen_requests) == 2
        # 纠偏前应先附加 assistant 上一轮原话，便于无状态模型理解纠偏上下文
        assert seen_requests[1][-2].role == "assistant"
        assert "我先查一下" in seen_requests[1][-2].content
        assert seen_requests[1][-1].role == "skill"
