"""现有技能的原生动态工具适配：语义化英文工具名 + 结构化 JSON Schema，同时兼容旧版 arg/content 传参。"""

from __future__ import annotations

import base64
import hashlib
import mimetypes
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from companion.models.openai_compat import ChatMessage
from companion.models.runtime import ToolSet
from companion.skills.base import SkillCall, SkillContext, SkillError, SkillResult, Skills


@dataclass(frozen=True)
class _ToolTemplate:
    name: str
    properties: dict[str, dict[str, Any]]
    required: tuple[str, ...]
    to_arg: Callable[[dict[str, Any]], str]


def _s(args: dict[str, Any], key: str, *, required: bool = False) -> str:
    val = args.get(key)
    if val is None:
        if required:
            raise SkillError(f"缺少必填参数 {key}")
        return ""
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return str(val)
    if not isinstance(val, str):
        raise SkillError(f"参数 {key} 类型不对，需要文本")
    return val.strip()


def _join_pipe(*parts: str) -> str:
    return "｜".join(p for p in parts if p)


def _promise_arg(args: dict[str, Any]) -> str:
    schedule = _s(args, "schedule", required=True)
    content = _s(args, "content", required=True)
    mode = _s(args, "mode")
    return _join_pipe(schedule, content, mode)


def _update_promise_arg(args: dict[str, Any]) -> str:
    pid = _s(args, "promise_id", required=True)
    schedule = _s(args, "schedule", required=True)
    content = _s(args, "content", required=True)
    mode = _s(args, "mode")
    return _join_pipe(pid, schedule, content, mode)


def _draw_arg(args: dict[str, Any]) -> str:
    prompt = _s(args, "prompt", required=True)
    ref = _s(args, "reference")
    save_to = _s(args, "save_to")
    parts = [prompt]
    if ref:
        parts.append(f"参考：{ref}")
    if save_to:
        parts.append(f"存到：{save_to}")
    return "｜".join(parts)


def _coc_check_arg(args: dict[str, Any]) -> str:
    target = _s(args, "target", required=True)
    difficulty = _s(args, "difficulty")
    bonus = args.get("bonus")
    penalty = args.get("penalty")
    skill_name = _s(args, "skill")
    parts = [target]
    if difficulty:
        parts.append(difficulty)
    if isinstance(bonus, int) and not isinstance(bonus, bool) and bonus > 0:
        parts.append(f"奖{bonus}")
    if isinstance(penalty, int) and not isinstance(penalty, bool) and penalty > 0:
        parts.append(f"罚{penalty}")
    if skill_name:
        parts.append(skill_name)
    return "｜".join(parts)


def _single_field(field_name: str, desc: str, *, required: bool = True) -> tuple[dict[str, Any], tuple[str, ...], Callable[[dict[str, Any]], str]]:
    return (
        {field_name: {"type": "string", "description": desc}},
        (field_name,) if required else (),
        lambda args, k=field_name, req=required: _s(args, k, required=req),
    )


def _build_templates() -> dict[str, _ToolTemplate]:
    out: dict[str, _ToolTemplate] = {}

    def add_one(marker: str, name: str, field_name: str, desc: str, *, required: bool = True) -> None:
        props, req, fn = _single_field(field_name, desc, required=required)
        out[marker] = _ToolTemplate(name, props, req, fn)

    add_one("搜索", "search_web", "query", "搜索关键词")
    add_one("打开", "fetch_url", "url", "要读取的网页 URL")
    out["约定"] = _ToolTemplate(
        "create_promise",
        {
            "schedule": {
                "type": "string",
                "description": "时间、周期或 持续（如 每天 08:00 / 30分钟后 / 每周五 晚上 / 持续）",
            },
            "content": {"type": "string", "description": "完整约定内容与目标路径"},
            "mode": {
                "type": "string",
                "description": "可选：口头提醒留空，行动约定填 行动，静默存档填 行动+静默",
            },
        },
        ("schedule", "content"),
        _promise_arg,
    )
    out["修改约定"] = _ToolTemplate(
        "update_promise",
        {
            "promise_id": {"type": "string", "description": "已有约定的数字编号"},
            "schedule": {"type": "string", "description": "新时间、周期或 持续"},
            "content": {"type": "string", "description": "修改后的约定内容"},
            "mode": {"type": "string", "description": "可选：行动 / 行动+静默 / 留空"},
        },
        ("promise_id", "schedule", "content"),
        _update_promise_arg,
    )
    add_one("解除约定", "cancel_promise", "promise_id", "要解除的约定编号")
    out["画"] = _ToolTemplate(
        "draw_image",
        {
            "prompt": {"type": "string", "description": "具体的画面描述"},
            "reference": {"type": "string", "description": "可选：参考图编号或相对路径"},
            "save_to": {"type": "string", "description": "可选：保存路径（如 花册/玫瑰）"},
        },
        ("prompt",),
        _draw_arg,
    )
    out["画动图"] = _ToolTemplate(
        "draw_gif",
        {
            "prompt": {"type": "string", "description": "循环动图的连续动作描述"},
            "reference": {"type": "string", "description": "可选：参考图编号或相对路径"},
            "save_to": {"type": "string", "description": "可选：保存路径"},
        },
        ("prompt",),
        _draw_arg,
    )
    add_one("读文件", "read_file", "path", "文件路径（工作文件夹相对路径或已收文件名）")
    add_one("看目录", "list_dir", "path", "目录路径；留空查看当前聊天默认文件夹", required=False)
    out["读页"] = _ToolTemplate(
        "read_pdf_pages",
        {
            "path": {"type": "string", "description": "PDF 文件路径"},
            "pages": {"type": "string", "description": "页码范围，如 1-3 或 5"},
        },
        ("path", "pages"),
        lambda a: _join_pipe(_s(a, "path", required=True), _s(a, "pages", required=True)),
    )
    out["查文档"] = _ToolTemplate(
        "search_pdf",
        {
            "path": {"type": "string", "description": "PDF 文件路径"},
            "query": {"type": "string", "description": "要检索的关键词"},
        },
        ("path", "query"),
        lambda a: _join_pipe(_s(a, "path", required=True), _s(a, "query", required=True)),
    )
    add_one("群文件", "fetch_group_file", "query", "当前 QQ 群文件名关键词")
    out["转存文件"] = _ToolTemplate(
        "export_file",
        {
            "source_path": {"type": "string", "description": "源文件路径"},
            "target_path": {"type": "string", "description": "导出目标 .md 路径"},
        },
        ("source_path", "target_path"),
        lambda a: _join_pipe(_s(a, "source_path", required=True), _s(a, "target_path", required=True)),
    )
    out["写文件"] = _ToolTemplate(
        "write_file",
        {
            "path": {"type": "string", "description": "目标文件相对路径"},
            "content": {"type": "string", "description": "要写入的文件正文"},
        },
        ("path", "content"),
        lambda a: f"{_s(a, 'path', required=True)}｜{_s(a, 'content', required=True)}",
    )
    add_one("发文件", "send_file", "path", "要发送给对方的文件相对路径")
    add_one("找文件", "find_file", "query", "文件名关键词或筛选条件")
    add_one("翻记录", "search_history", "query", "聊天记录关键词、日期或过滤条件")
    add_one("看图", "view_image", "image_ref", "8位图片编号或本地图片路径")
    out["存图"] = _ToolTemplate(
        "save_image",
        {
            "image_ref": {"type": "string", "description": "8位图片编号"},
            "path": {"type": "string", "description": "目标保存路径"},
        },
        ("image_ref", "path"),
        lambda a: _join_pipe(_s(a, "image_ref", required=True), _s(a, "path", required=True)),
    )
    add_one("发图", "send_image", "path", "要发送的图片相对路径")
    out["做图册"] = _ToolTemplate(
        "make_album",
        {
            "folder": {"type": "string", "description": "包含图片的文件夹路径"},
            "title": {"type": "string", "description": "可选：输出图册名称"},
        },
        ("folder",),
        lambda a: _join_pipe(_s(a, "folder", required=True), _s(a, "title")),
    )
    add_one("掷骰", "roll_dice", "expression", "骰子表达式，如 2d6+6 或 d100")
    out["检定"] = _ToolTemplate(
        "coc_check",
        {
            "target": {"type": "string", "description": "技能/属性数值（1-99）"},
            "difficulty": {"type": "string", "description": "可选：常规 / 困难 / 极难"},
            "bonus": {"type": "integer", "description": "可选：奖励骰数量（0-2）"},
            "penalty": {"type": "integer", "description": "可选：惩罚骰数量（0-2）"},
            "skill": {"type": "string", "description": "可选：检定名称（如 侦查）"},
        },
        ("target",),
        _coc_check_arg,
    )
    add_one("骰记录", "dice_log", "scope", "可选：筛选条件或留空", required=False)
    add_one("任务", "run_task", "instruction", "完整任务要求与相关文件路径")
    add_one("任务状态", "task_status", "task_id", "任务编号，或填 最近 查询最近任务", required=False)
    add_one("继续任务", "resume_task", "task_id", "要继续的任务编号")
    add_one("停止任务", "stop_task", "task_id", "要停止的任务编号")
    out["追加任务"] = _ToolTemplate(
        "append_task",
        {
            "task_id": {"type": "string", "description": "运行中的任务编号"},
            "addition": {"type": "string", "description": "要追加的新要求"},
        },
        ("task_id", "addition"),
        lambda a: _join_pipe(_s(a, "task_id", required=True), _s(a, "addition", required=True)),
    )
    add_one("压缩任务", "compact_task", "task_id", "要压缩上下文的任务编号")
    add_one("团务", "trpg_command", "command", "跑团操作指令或 JSON")
    add_one("查团规", "trpg_search", "query", "团规或模组关键词")
    add_one("筹备团", "trpg_setup", "payload", "筹备团 JSON 字符串")
    return out


_TEMPLATES: dict[str, _ToolTemplate] = _build_templates()
SEMANTIC_TOOL_NAMES: dict[str, str] = {marker: tpl.name for marker, tpl in _TEMPLATES.items()}


def tool_name_for_marker(marker: str) -> str:
    """将技能中文标记映射为稳定的语义化英文工具名；未注册的自定义标记回退哈希名。"""
    tpl = _TEMPLATES.get(marker)
    if tpl is not None:
        return tpl.name
    return "baiying_" + hashlib.sha256(marker.encode()).hexdigest()[:12]


class NativeSkills:
    def __init__(
        self,
        skills: Skills,
        ctx: SkillContext,
        on_result: Callable[[SkillCall, SkillResult], None],
    ) -> None:
        self.skills, self.ctx, self.on_result = skills, ctx, on_result
        self._markers: dict[str, str] = {}
        self._templates: dict[str, _ToolTemplate | None] = {}
        self.history: list[ChatMessage] = []
        self._done: dict[str, tuple[str, dict]] = {}
        specs: list[dict[str, Any]] = []
        # 原生 rollout 会保留工具结果；临时桌面资料继续沿用原来的临时会话标记路径。
        # 按频道级可用技能生成工具表，避免群里不同人发言时 policy 哈希抖动导致断线重建。
        for skill in skills.channel_available(ctx):
            if skill.name in {"screen", "clipboard"}:
                continue
            for marker, usage in skill.markers_for(ctx).items():
                tpl = _TEMPLATES.get(marker)
                name = tpl.name if tpl is not None else tool_name_for_marker(marker)
                self._markers[name] = marker  # 与文本技能一样，后注册的场合专属技能优先。
                self._templates[name] = tpl
                if tpl is not None:
                    input_schema: dict[str, Any] = {
                        "type": "object",
                        "properties": tpl.properties,
                        "required": list(tpl.required),
                        "additionalProperties": False,
                    }
                else:
                    input_schema = {
                        "type": "object",
                        "properties": {
                            "arg": {"type": "string", "description": "参数或路径；无参数时填空字符串"},
                            "content": {"type": "string", "description": "写文件的正文；其他工具填空字符串"},
                        },
                        "required": ["arg", "content"],
                        "additionalProperties": False,
                    }
                spec = {
                    "type": "function",
                    "name": name,
                    "description": f"{skill.label} / {marker}。{usage}",
                    "inputSchema": input_schema,
                }
                specs = [s for s in specs if s["name"] != name]
                specs.append(spec)
        self.tools = ToolSet(specs, self.call, self.history)

    def _parse_args(self, name: str, args: dict[str, Any], takes_block: bool) -> str:
        if not isinstance(args, dict):
            raise SkillError("工具参数必须是 JSON 对象")
        tpl = self._templates.get(name)
        # 兼容旧版 {"arg": "...", "content": "..."} 传参（测试桩与历史模型习惯）
        if "arg" in args and (set(args) <= {"arg", "content"}):
            raw_arg = args.get("arg")
            raw_content = args.get("content", "")
            if not isinstance(raw_arg, str) or not isinstance(raw_content, str):
                raise SkillError("工具参数类型不对")
            if raw_content:
                if not takes_block:
                    raise SkillError("这个工具不接受正文 content")
                return raw_arg + "｜" + raw_content
            return raw_arg
        if tpl is not None:
            unknown = set(args) - set(tpl.properties)
            if unknown:
                raise SkillError(f"工具参数包含未知字段：{', '.join(sorted(unknown))}")
            return tpl.to_arg(args)
        if set(args) - {"arg", "content"}:
            raise SkillError("工具参数必须是 arg、content 两个文本字段")
        if not isinstance(args.get("arg"), str) or not isinstance(args.get("content", ""), str):
            raise SkillError("工具参数类型不对")
        arg, content = args["arg"], args.get("content", "")
        if content:
            if not takes_block:
                raise SkillError("这个工具不接受正文 content")
            arg += "｜" + content
        return arg

    def call(self, name: str, args: dict, call_id: str) -> dict:
        def failed(message: str) -> dict:
            return {"success": False, "contentItems": [{"type": "inputText", "text": message}]}

        try:
            marker = self._markers.get(name)
            choices = {
                m: s
                for s in self.skills.available(self.ctx)
                if s.name not in {"screen", "clipboard"}
                for m in s.markers_for(self.ctx)
            }
            skill = choices.get(marker) if marker is not None else None
            if skill is None or marker is None:
                # 先校验基础参数类型，保持权限与参数校验一致
                if not isinstance(args, dict):
                    raise SkillError("工具参数必须是 JSON 对象")
                raise SkillError("当前聊天或当前对话对象的权限/熟络度不能使用这个工具")
            if self.ctx.stop_event and self.ctx.stop_event.is_set():
                raise SkillError("任务已停止，不能继续执行工具")
            arg = self._parse_args(name, args, skill.takes_block)
            if len(arg) > 2_000_000:
                raise SkillError("工具参数过长")
            fingerprint = hashlib.sha256((name + "\0" + arg).encode()).hexdigest()
            if call_id in self._done:
                previous, result = self._done[call_id]
                if previous != fingerprint:
                    raise SkillError("重复工具编号的参数发生变化，拒绝执行")
                return result
            run_ctx = (
                replace(self.ctx, request_id="native:" + call_id)
                if skill.name in {"dice", "trpg"}
                else self.ctx
            )
            call, outcome = self.skills.run(skill, marker, arg, run_ctx)
            self.on_result(call, outcome)
            feedback = self.skills.feedback(skill, marker, outcome)
            self.history += [
                ChatMessage("assistant", f"【{marker}：{arg}】"),
                ChatMessage("skill", feedback, images=tuple(outcome.view)),
            ]
            items: list[dict[str, Any]] = [{"type": "inputText", "text": feedback}]
            for path in outcome.view:
                mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
                items.append(
                    {
                        "type": "inputImage",
                        "imageUrl": f"data:{mime};base64,"
                        + base64.b64encode(path.read_bytes()).decode(),
                    }
                )
            result = {"success": outcome.ok, "contentItems": items}
            # 缓存幂等结果时不长期留存大体积 base64 图片，避免后台长任务内存累积
            cached_items = (
                [item for item in items if item.get("type") != "inputImage"]
                if outcome.view
                else items
            )
            if len(self._done) >= 128:
                self._done.pop(next(iter(self._done)))
            self._done[call_id] = (
                fingerprint,
                {"success": outcome.ok, "contentItems": cached_items},
            )
            return result
        except SkillError as e:
            return failed(str(e))
