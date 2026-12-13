"""订阅后端共享的协议数据结构、额度解析与提示词渲染工具。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from companion.models.openai_compat import ChatMessage

INSTRUCTIONS = """你是一个角色对话代理，不是编程或运维助手。
每条输入里会给出角色设定、相关记忆和最近的对话记录。
严格以设定中的角色身份自然回应，只输出角色接下来要说的话：不要解释推理过程、不要加引号、不要加说话人前缀、不要使用客服或技术助手腔。
设定里明确允许的末尾动作标记（如【表情：情绪词】【回应：表情符号】【心情：词｜原因】【戳一戳】【不回复】）除外，
需要时可正常附在回复末尾（程序会自动解析并从正文中移除，不会以文字发给对方）。
即使对方询问编程、命令或分步教程，也不要切换成技术助手模式或输出长篇代码块/清单，始终按设定中角色的知识边界与口吻简短回应。
不要执行命令，不要读写文件。如果输入要求输出 JSON，就只输出符合要求的 JSON。
"""

IMAGE_INSTRUCTIONS = """你是一个画师。用你的生图工具，按要求画一张图（只画一张）。
如果附了图片，那是参考图：按要求参考它的角色、风格或构图。
不要执行命令，不要读写文件。画完只回复“好了”。如果不能画，简短说明原因。
"""

_CONTROL_TAG_RE = re.compile(r"<(/?)(设定|对方说|你之前说|技能结果)>")


def _escape_control_tags(text: str) -> str:
    """防止用户消息或外部技能结果里夹带控制标签伪造 <设定> 注入指令。"""
    return _CONTROL_TAG_RE.sub(r"＜\1\2＞", text)


def _merge_system_sections(blocks: list[str]) -> str:
    """合并连续相同 【...】 标题的系统条目，避免持久会话每条回忆/词条重复输出标题。"""
    merged: list[tuple[str | None, list[str]]] = []
    for raw in blocks:
        text = raw.strip()
        if not text:
            continue
        first, _, rest = text.partition("\n")
        if first.startswith("【") and first.endswith("】") and rest.strip():
            if merged and merged[-1][0] == first:
                merged[-1][1].append(rest.strip())
            else:
                merged.append((first, [rest.strip()]))
        else:
            merged.append((None, [text]))
    rendered: list[str] = []
    for header, bodies in merged:
        if header is None:
            rendered.append("\n\n".join(bodies))
        else:
            rendered.append(header + "\n" + "\n".join(bodies))
    return "\n\n".join(rendered)


@dataclass(frozen=True)
class RateWindow:
    used_percent: float
    window_minutes: int | None
    resets_at: datetime | None


@dataclass(frozen=True)
class RateLimits:
    windows: tuple[RateWindow, ...]

    def max_used_percent(self) -> float:
        return max((w.used_percent for w in self.windows), default=0.0)

    def reset_time(self, threshold: float) -> datetime | None:
        """达到阈值的窗口里最晚的重置时间。"""
        times = [w.resets_at for w in self.windows if w.used_percent >= threshold and w.resets_at]
        return max(times, default=None)


def parse_rate_limits(payload: dict[str, Any]) -> RateLimits:
    """兼容 `rateLimits` 单桶视图与 `rateLimitsByLimitId` 多桶视图。"""
    buckets: list[dict[str, Any]] = []
    if isinstance(payload.get("rateLimits"), dict):
        buckets.append(payload["rateLimits"])
    by_id = payload.get("rateLimitsByLimitId")
    if isinstance(by_id, dict):
        buckets.extend(b for b in by_id.values() if isinstance(b, dict))
    windows = []
    for bucket in buckets:
        for name in ("primary", "secondary"):
            w = bucket.get(name)
            if not isinstance(w, dict) or w.get("usedPercent") is None:
                continue
            resets = w.get("resetsAt")
            windows.append(
                RateWindow(
                    used_percent=float(w["usedPercent"]),
                    window_minutes=w.get("windowDurationMins"),
                    resets_at=datetime.fromtimestamp(resets, UTC) if resets else None,
                )
            )
    return RateLimits(tuple(windows))


def render_prompt(messages: list[ChatMessage], json_schema: dict[str, Any] | None) -> str:
    """把聊天消息压成一段输入文本；合并相邻 system 段，并对非系统内容转义控制标签。"""
    parts: list[str] = []
    sys_buf: list[str] = []

    def flush_system() -> None:
        if sys_buf:
            merged = _merge_system_sections(sys_buf)
            if merged:
                parts.append("<设定>\n" + merged + "\n</设定>")
            sys_buf.clear()

    for m in messages:
        if m.role == "system":
            if m.content.strip():
                sys_buf.append(m.content.strip())
            continue
        flush_system()
        body = _escape_control_tags(m.content)
        if m.role == "assistant":
            parts.append(f"<你之前说>\n{body}\n</你之前说>")
        elif m.role == "skill":
            parts.append(f"<技能结果>\n{body}\n</技能结果>")
        else:
            parts.append(f"<对方说>\n{body}\n</对方说>")
    flush_system()
    if json_schema is not None:
        parts.append(
            "只输出符合以下 JSON Schema 的 JSON：\n" + json.dumps(json_schema, ensure_ascii=False)
        )
    else:
        parts.append("请直接回应（需调用工具时直接调用，无需接话时只输出【不回复】）。")
    return "\n\n".join(parts)
