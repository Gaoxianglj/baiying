"""单轮对话执行器与回复后处理管线（从 Companion 拆分以降低耦合）。"""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from companion.core.actions import Actions, split_actions
from companion.core.context import ContextBundle
from companion.life import split_mood
from companion.models.openai_compat import ChatMessage, ChatResult
from companion.skills import SkillCall, SkillContext, SkillResult
from companion.skills.base import SkillError
from companion.skills.native import NativeSkills
from companion.stickers import split_sticker

if TYPE_CHECKING:
    from companion.core.companion import Companion

log = logging.getLogger(__name__)

SILENT_MARK = re.compile(r"[【\[]\s*(不回复|SILENT)\s*[】\]]", re.IGNORECASE)
IMAGE_REF_NOTE = re.compile(r"（图片编号：[^）]*）")  # 程序标的，万一被她照抄了也不发出去

_PACT_QUERY_RE = re.compile(
    r"约定|约好|一言为定|以后每天|每天都?(?:画|写|发|记|存|提醒|叫)|"
    r"每(?:周|星期)[一二三四五六日天]?都?(?:画|写|发|记|存|提醒|叫)|"
    r"以后(?:别|不要|不许)(?:再)?(?:发|提|说)"
)
_PACT_ACCEPT_RE = re.compile(
    r"约好|一言为定|记下(?:了|啦|这个约定)|以后每天|每天都|每周都|绝不(?:会)?(?:再)?发|不会再发"
)
_PACT_CANCEL_QUERY_RE = re.compile(
    r"(?:解除|取消|停掉|不用再|别再|先停).{0,12}(?:约定|提醒|画|花册|写)"
)
_PACT_CANCEL_ACCEPT_RE = re.compile(r"解除|取消|停下|先停|不画了|不再提醒|那就先不")
_UNFULFILLED_SEARCH_RE = re.compile(
    r"(?:我|先|得|去).{0,4}(?:查一下|查查|搜一下|搜搜|查一查|搜一搜)"
)


@dataclass
class CleanedReply:
    """统一清理模型输出后的结果：正文、想配的表情情绪、附带动作与是否沉默。"""

    text: str
    wanted_sticker: str | None
    actions: Actions
    silent: bool


def clean_reply(
    raw_text: str,
    *,
    strip_markers: Callable[[str], str],
    take_mood: Callable[[str], str],
    strip_image_ref: bool = True,
    clear_on_silent: bool = False,
    merge_voice: bool = False,
) -> CleanedReply:
    """统一清理技能标记、心情标记、图片编号、表情包标记、动作标记与【不回复】。"""
    text = take_mood(strip_markers(raw_text))
    if strip_image_ref:
        text = IMAGE_REF_NOTE.sub("", text)
    text, wanted = split_sticker(text)
    text, actions = split_actions(text)
    if merge_voice and actions.voice:
        text = f"{text} {actions.voice}".strip()
    silent = bool(SILENT_MARK.search(text))
    if silent and clear_on_silent:
        text, wanted = "", None
    else:
        text = SILENT_MARK.sub("", text).strip()
    return CleanedReply(text=text, wanted_sticker=wanted, actions=actions, silent=silent)


class TurnRunner:
    """负责一轮对话里的模型调用、技能执行循环与漏调纠偏。"""

    def __init__(self, companion: Companion) -> None:
        self.c = companion

    def chat_with_skills(
        self,
        bundle: ContextBundle,
        ctx: SkillContext | None,
        on_interim: Callable[[str], None] | None,
    ) -> tuple[ChatResult, list[SkillCall]]:
        """生成回复；她写了技能标记就执行，把结果交回给她，直到她给出最终回复。"""
        c = self.c
        messages = list(bundle.messages)
        calls: list[SkillCall] = []
        temporary: list[Path] = []  # 这一轮说完就删的图（屏幕、剪贴板）
        session_key = bundle.session_key
        session_messages = list(bundle.session_messages or messages)
        session_bootstrap = list(session_messages)
        turn_tail = [
            m for m in (bundle.session_messages or []) if m.role == "system" and m.event_id is None
        ]
        session_prefix_and_history = [
            m
            for m in (bundle.session_messages or messages)
            if not (m.role == "system" and m.event_id is None)
        ]

        rounds = 0
        consecutive_failures = 0

        def native_result(call: SkillCall, outcome: SkillResult) -> None:
            nonlocal consecutive_failures
            calls.append(call)
            consecutive_failures = 0 if outcome.ok else consecutive_failures + 1
            if outcome.temporary:
                temporary.extend(outcome.view)

        bridge = (
            NativeSkills(c.skills, ctx, native_result)
            if ctx and c.config.models.subscription.native_tools
            else None
        )
        discovery_retry = False
        promise_retry = False
        search_retry = False
        try:
            while True:
                rounds += 1
                if ctx and ctx.stop_event and ctx.task_id and ctx.stop_event.is_set():
                    raise SkillError("任务已停止")
                group_prefer = c._group_prefer(ctx)
                result = c.gateway.chat(
                    messages,
                    purpose="chat",
                    session_key=session_key,
                    session_messages=session_messages,
                    session_bootstrap=session_bootstrap,
                    tools=bridge.tools if bridge else None,
                    **({"prefer": group_prefer} if group_prefer is not None else {}),
                )
                found = c.skills.find(result.text, ctx)
                if found is None or rounds >= 50 or consecutive_failures >= 5:
                    if found is not None:
                        log.warning(
                            "单轮对话技能链触发熔断（%d 轮，连续失败 %d 次），提前结束",
                            rounds,
                            consecutive_failures,
                        )
                        return result, calls
                    nudge = self._maybe_nudge(
                        result.text,
                        ctx,
                        calls,
                        discovery_retry=discovery_retry,
                        promise_retry=promise_retry,
                        search_retry=search_retry,
                        native_tools=bridge is not None,
                    )
                    if nudge is not None:
                        kind, reminder = nudge
                        if kind == "discovery":
                            discovery_retry = True
                        elif kind == "promise":
                            promise_retry = True
                        else:
                            search_retry = True
                        assistant_prev = ChatMessage("assistant", result.text)
                        messages.extend([assistant_prev, reminder])
                        session_messages = (
                            [reminder, *turn_tail]
                            if result.raw.get("session_key") == session_key and session_key
                            else [*session_prefix_and_history, assistant_prev, reminder, *turn_tail]
                        )
                        session_bootstrap.extend([assistant_prev, reminder])
                        continue
                    return result, calls
                before, skill, marker, arg = found
                assert ctx is not None
                interim = split_actions(split_sticker(split_mood(before)[0])[0])[0]
                interim = SILENT_MARK.sub("", interim).strip()
                if interim:
                    interim_event = c.ingest.record_self(
                        body=ctx.body, channel=ctx.channel, content=interim, ts=ctx.now
                    )
                    c.gateway.note_response(result, interim_event.id)
                    if on_interim is not None:
                        on_interim(interim)
                call, outcome = c.skills.run(skill, marker, arg, ctx)
                calls.append(call)
                consecutive_failures = 0 if outcome.ok else consecutive_failures + 1
                if outcome.temporary:
                    temporary += outcome.view
                if outcome.temporary or skill.name in ("screen", "clipboard"):
                    # 临时图片、剪贴板文字都不进入持久 rollout，继续使用原来的完整本轮提示词。
                    session_key = None
                said = before + (f"【{marker}：{arg}】" if arg else f"【{marker}】")
                messages += [
                    ChatMessage("assistant", said),
                    ChatMessage(
                        "skill",
                        c.skills.feedback(skill, marker, outcome),
                        images=tuple(outcome.view),
                    ),
                ]
                session_bootstrap += messages[-2:]
                # 原生线程已保存本轮设定与页脚，中间工具回传只补交最新技能结果与一句极简续答提示。
                session_messages = (
                    [
                        *messages[-1:],
                        ChatMessage("system", "请根据上面的技能结果接着回应，不要重复已说过的话。"),
                    ]
                    if result.raw.get("session_key") == session_key and session_key
                    else [*session_prefix_and_history, *messages[-2:], *turn_tail]
                )
        finally:
            for path in temporary:
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)

    def _maybe_nudge(
        self,
        reply_text: str,
        ctx: SkillContext | None,
        calls: list[SkillCall],
        *,
        discovery_retry: bool,
        promise_retry: bool,
        search_retry: bool,
        native_tools: bool = False,
    ) -> tuple[str, ChatMessage] | None:
        if ctx is None:
            return None
        file_request = bool(
            re.search(
                r"(?:读|找|打开|载入|导入|使用|用这|用之前|能看到|看得到|还记得|查).{0,35}"
                r"(?:文件|附件|规则|模板|人物卡|角色卡|这份|这些)|\.(?:pdf|xlsx|md|docx|zip)",
                ctx.query,
                re.I,
            )
        )
        refusing_file = re.search(
            r"看不到|读不到|重新.{0,8}(?:上传|发送|附上)|补发|贴.{0,8}(?:正文|内容)|没有.{0,8}正文",
            reply_text,
        )
        used_discovery = any(
            c.skill == "find_files" or (c.skill == "read_files" and c.ok) for c in calls
        )
        if file_request and refusing_file and not used_discovery and not discovery_retry:
            return (
                "discovery",
                ChatMessage(
                    "skill",
                    "请先在当前聊天调用找文件或看目录并读取实际资料；"
                    "若本地缺少且提供了群文件工具，再查当前QQ群文件。完成查找前不要要求重传或贴正文。",
                ),
            )
        if (
            not promise_retry
            and self.c.skills.can_use("约定", ctx)
            and not any(c.skill == "reminders" for c in calls)
        ):
            missed_create = bool(
                _PACT_QUERY_RE.search(ctx.query) and _PACT_ACCEPT_RE.search(reply_text)
            )
            missed_cancel = bool(
                self.c.reminders.pending(ctx.channel)
                and _PACT_CANCEL_QUERY_RE.search(ctx.query)
                and _PACT_CANCEL_ACCEPT_RE.search(reply_text)
            )
            if missed_create or missed_cancel:
                hint = (
                    "调用 create_promise / update_promise / cancel_promise 工具写入约定本。"
                    if native_tools
                    else "调用【约定】、【修改约定】或【解除约定】写入约定本。"
                )
                return (
                    "promise",
                    ChatMessage(
                        "skill",
                        f"你刚才在回复里答应了建立、调整或解除约定，但还没有{hint}"
                        "若确实达成了约定或解约，请先调用对应工具再回复；"
                        "若无需变更约定本，请直接给出回复且不要口头承诺自动执行。",
                    ),
                )
        if (
            not search_retry
            and self.c.skills.can_use("搜索", ctx)
            and not any(c.skill == "search" for c in calls)
            and _UNFULFILLED_SEARCH_RE.search(reply_text)
        ):
            search_how = (
                "调用 search_web 工具"
                if native_tools
                else "静默调用【搜索：关键词】（标记前不要写过渡语）"
            )
            return (
                "search",
                ChatMessage(
                    "skill",
                    f"你刚才说要去查一下，但还没有调用搜索工具。请立刻{search_how}，"
                    "拿到真实结果后再自然回复。",
                ),
            )
        return None
