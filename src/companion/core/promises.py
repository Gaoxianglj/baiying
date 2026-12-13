"""约定与提醒执行器（从 Companion 拆分以保持核心门面简洁）。"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from companion import media
from companion.core.turn import clean_reply
from companion.models.openai_compat import ChatMessage, ChatResult, ModelError
from companion.skills import Skill, SkillCall, SkillContext, SkillResult, Skills
from companion.skills.native import NativeSkills
from companion.skills.reminder import Promise, Reminder
from companion.stickers import Sticker

if TYPE_CHECKING:
    from companion.core.companion import Companion

log = logging.getLogger(__name__)

REMINDER_LATE = timedelta(minutes=5)  # 迟了超过这么久，就让她说明迟到了
PROMISE_SAFE_SKILLS = {
    "search",
    "image",
    "pictures",
    "files",
    "send_files",
    "read_files",
    "export_text",
    "write_files",
    "find_files",
    "history",
    "document_pages",
}


@dataclass
class PromiseOutcome:
    ok: bool = True
    text: str = ""
    sticker: Sticker | None = None
    images: list[Path] = field(default_factory=list)
    files: list[Path] = field(default_factory=list)
    summary: str = ""
    defer_minutes: int = 0


class PromiseRunner:
    """负责到点提醒的文本生成、行动约定的受控技能执行与履约记录。"""

    def __init__(self, companion: Companion) -> None:
        self.c = companion

    def remind_text(self, reminder: Reminder, now: datetime) -> tuple[str, Sticker | None]:
        """到点了：让她用自己的话提醒。这时还没发出去，发成功后再调 promise_sent 记下。"""
        c = self.c
        who = c._display(reminder.person_id)
        due = reminder.due or now
        late = now - due
        lateness = ""
        flexible = bool(reminder.repeat and reminder.repeat.flexible)
        if late > (timedelta(hours=12) if flexible else REMINDER_LATE):
            lateness = (
                f"这条本该在 {due.astimezone():%m月%d日 %H:%M} 提醒，现在已经迟了，"
                "先说明一下迟到了。"
            )
        history_note = ""
        if reminder.history:
            history_note = "（上次说过：" + reminder.history[-1] + "，这次换个自然的说法。）"
        note = (
            f"（到时间了。你和{who}之前约好提醒：{reminder.what}。{lateness}{history_note}"
            "用你自己的语气提醒 ta，一两句话，把要做的事说清楚；"
            "可以结合你们的关系和你现在的心情，不要说成“提醒您”这样的通知。）"
        )
        fallback = f"到时间啦，提醒你：{reminder.what}", None
        cfg = c.config.stickers
        emotions = (
            c.stickers.emotions()
            if cfg.enabled and len(c.stickers) >= cfg.min_library
            else []
        )
        bundle = c.context.build(
            person_id=reminder.person_id,
            body="qq",
            channel=reminder.channel,
            query=reminder.what,
            now=now,
            sticker_emotions=emotions,
            reply_mode="reminder",
            initiative=note,
        )
        try:
            result = c.gateway.chat(bundle.messages, purpose="reminder")
        except ModelError as e:
            log.warning("写提醒的话失败，直接提醒：%s", e)
            return fallback
        cleaned = clean_reply(
            result.text,
            strip_markers=c.skills.strip_markers,
            take_mood=lambda t: c._take_mood(t, reminder.channel, reminder.person_id, now),
            strip_image_ref=False,
            merge_voice=True,
        )
        if not cleaned.text:
            return fallback
        sticker = (
            c._choose_sticker(reminder.channel, cleaned.wanted_sticker, now)
            if cleaned.wanted_sticker and emotions
            else None
        )
        return cleaned.text, sticker

    def fulfill_promise(self, promise: Promise, now: datetime) -> PromiseOutcome:
        """执行一条到点的约定或提醒：口头提醒走快速通道，行动约定可调用受控技能完成产物。"""
        if promise.kind != "action":
            text, sticker = self.remind_text(promise, now)
            return PromiseOutcome(ok=True, text=text, sticker=sticker, summary=text[:80])
        return self._fulfill_action_promise(promise, now)

    def _fulfill_action_promise(self, promise: Promise, now: datetime) -> PromiseOutcome:
        c = self.c
        who = c._display(promise.person_id)
        is_private = promise.channel.startswith("private:")
        person = c.people.get(promise.person_id)
        qq_accs = set(person.accounts.get("qq") or []) if person else set()
        is_owner = bool(qq_accs & set(c.config.qq.owner_accounts))
        ctx = SkillContext(
            body="qq",
            channel=promise.channel,
            person_id=promise.person_id,
            private=is_private,
            owner=is_owner,
            now=now,
            query=promise.what,
        )

        runner_self = self
        paint_notes: list[str] = []
        paint_failed = False

        class _SyncPromiseSkills(Skills):
            def run(
                self, skill: Skill, marker: str, arg: str, run_ctx: SkillContext
            ) -> tuple[SkillCall, SkillResult]:
                nonlocal paint_failed
                call, res = super().run(skill, marker, arg, run_ctx)
                if res.later is not None:
                    painted = res.later()
                    call.later = None
                    res.later = None
                    call.ok = painted.ok
                    res.ok = painted.ok
                    if painted.ok:
                        saved_imgs = runner_self._save_promise_images(painted)
                        call.images = saved_imgs
                        res.images = saved_imgs
                        if painted.note:
                            paint_notes.append(painted.note)
                        res.text = (
                            f"已经画好并处理完毕{painted.note}：{painted.text[:220]}。"
                            "图片已就绪，不需要再重复调用【画】。"
                        )
                    else:
                        paint_failed = True
                        res.text = painted.text
                elif skill.name == "image" and not res.ok:
                    paint_failed = True
                return call, res

        action_skills = _SyncPromiseSkills(
            [s for s in c.skills.all if s.name in PROMISE_SAFE_SKILLS],
            c.config.skills,
            c.config.data_dir / "skills.jsonl",
        )
        skill_prompt, skill_notes = action_skills.prompt_parts(ctx)
        history_block = (
            "过往履约记录（最近几次已经做过的，注意保持连贯、避免重复同一内容）：\n"
            + "\n".join(f"- {h}" for h in promise.history[-10:])
            if promise.history
            else "过往履约记录：（这是第一次履约）"
        )
        delivery_hint = (
            "这个约定设为静默完成：把产物存好后，最后只写一句简短记录说明今天做了什么，不会发消息打扰对方。"
            if promise.notify == "quiet"
            else (
                f"把事情真正做完并保存好后，用你自己的语气自然地告诉{who}一声"
                "（一两句话，像记着约定主动分享，不要像机器汇报）。"
            )
        )
        note = (
            f"（到了你和{who}约定的执行时间：{promise.what}\n"
            f"{history_block}\n"
            "请先调用需要的技能真正把事情完成（例如：要求每次不重样时先【看目录】或【读文件】核对已有内容；"
            "画画并存入文件夹用【画：具体画面描述｜存到：文件夹/文件名】；"
            "需要生成整本 PDF 图册可在存好图后用【做图册：文件夹｜名字】；"
            f"写文字存档用【写文件：路径】）。\n{delivery_hint}）"
        )
        cfg = c.config.stickers
        emotions = (
            c.stickers.emotions()
            if cfg.enabled and len(c.stickers) >= cfg.min_library and promise.notify == "always"
            else []
        )
        bundle = c.context.build(
            person_id=promise.person_id,
            body="qq",
            channel=promise.channel,
            query=promise.what,
            now=now,
            sticker_emotions=emotions,
            reply_mode="promise_action",
            extra_sections=[skill_prompt] if skill_prompt else None,
            dynamic_sections=skill_notes,
            initiative=note,
            show_image_refs=action_skills.can_use("看图", ctx),
        )

        messages = list(bundle.messages)
        calls: list[SkillCall] = []
        bridge = (
            NativeSkills(action_skills, ctx, lambda call, _out: calls.append(call))
            if c.config.models.subscription.native_tools
            else None
        )
        result: ChatResult | None = None
        loop_completed = False
        model_error: ModelError | None = None
        try:
            for _ in range(8):
                result = c.gateway.chat(
                    messages,
                    purpose="promise",
                    tools=bridge.tools if bridge else None,
                )
                found = action_skills.find(result.text, ctx)
                if found is None:
                    loop_completed = True
                    break
                before, skill, marker, arg = found
                call, outcome = action_skills.run(skill, marker, arg, ctx)
                calls.append(call)
                said = before + (f"【{marker}：{arg}】" if arg else f"【{marker}】")
                messages += [
                    ChatMessage("assistant", said),
                    ChatMessage(
                        "skill",
                        action_skills.feedback(skill, marker, outcome),
                        images=tuple(outcome.view),
                    ),
                ]
            if not loop_completed:
                result = c.gateway.chat(messages, purpose="promise")
                loop_completed = action_skills.find(result.text, ctx) is None
        except ModelError as e:
            model_error = e
            log.warning("执行约定 %d 失败：%s", promise.id, e)

        images = [p for call in calls for p in call.images]
        files = [p for call in calls for p in call.files]
        mutating = {"write_files", "pictures", "image", "export_text"}
        mutating_ok = (
            any(call.ok and call.skill in mutating for call in calls)
            or bool(images)
            or bool(files)
        )
        any_skill_failed = any(not call.ok for call in calls)
        if model_error is not None and not mutating_ok:
            return PromiseOutcome(ok=False, defer_minutes=15)
        if (paint_failed or any_skill_failed or not loop_completed) and not mutating_ok:
            log.info("约定 %d 尚未产生有效结果或工具失败，推迟重试", promise.id)
            return PromiseOutcome(ok=False, defer_minutes=20)
        if result is None and not mutating_ok:
            return PromiseOutcome(ok=False, defer_minutes=15)

        raw_source = result.text if result is not None else ""
        cleaned = clean_reply(
            raw_source,
            strip_markers=action_skills.strip_markers,
            take_mood=lambda t: c._take_mood(t, promise.channel, promise.person_id, now),
            strip_image_ref=True,
            merge_voice=True,
        )
        text = cleaned.text
        if promise.notify == "always" and not text:
            text = f"按我们约好的，今天这件事做好啦：{promise.what}"

        step_bits = [f"{call.marker}({call.arg[:30]})" for call in calls if call.ok]
        summary_parts = [*step_bits, *paint_notes]
        if text:
            summary_parts.append(text[:60])
        summary = "｜".join(summary_parts) or promise.what[:60]

        if promise.notify == "quiet":
            return PromiseOutcome(ok=True, summary=summary)
        sticker = (
            c._choose_sticker(promise.channel, cleaned.wanted_sticker, now)
            if cleaned.wanted_sticker and emotions
            else None
        )
        return PromiseOutcome(
            ok=True,
            text=text,
            sticker=sticker,
            images=images,
            files=files,
            summary=summary,
        )

    def _save_promise_images(self, result: SkillResult) -> list[Path]:
        c = self.c
        paths: list[Path] = []
        for image in result.images:
            try:
                stored = c.media.save(image.read_bytes())
            except (OSError, media.MediaError) as e:
                log.warning("保存履约图片失败：%s", e)
                continue
            gif = image.suffix.lower() == ".gif"
            paths.append(
                (c.media.original_for(stored.digest) or stored.path) if gif else stored.path
            )
        return paths

    def promise_sent(self, promise: Promise, outcome: PromiseOutcome, now: datetime) -> None:
        """约定已履行（并发出通知或静默落盘）：记录事件、生活轨迹并推进到下一周期。"""
        c = self.c
        if promise.notify == "always" and outcome.text:
            c.ingest.record_self(
                body="qq",
                channel=promise.channel,
                content=outcome.text,
                ts=now,
                meta={"reminder": promise.id, "promise_kind": promise.kind},
            )
        if outcome.sticker is not None:
            c._record_sticker("qq", promise.channel, outcome.sticker, now)
        if outcome.images:
            c._record_sent_images("qq", promise.channel, outcome.images, now)
        if outcome.files:
            c._record_files("qq", promise.channel, outcome.files, now)
        if promise.kind == "action":
            c.life.days.append(
                now,
                "activities",
                {
                    "ts": now.isoformat(),
                    "kind": "promise",
                    "title": f"履约：{promise.what[:30]}",
                    "summary": outcome.summary[:80],
                },
            )
        c.reminders.finish(promise.id, now, summary=outcome.summary)
