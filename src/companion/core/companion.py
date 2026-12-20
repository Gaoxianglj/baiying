"""把记忆核心的各部分装配在一起：身体（命令行、QQ、MC）只需要调用这里。"""

from __future__ import annotations

import contextlib
import json
import logging
import random
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from companion import media
from companion.config import Config
from companion.core.actions import Actions
from companion.core.context import _STYLE_RULES, ContextAssembler, ContextBundle
from companion.core.extract import Extraction, SessionExtractor, ended, split_sessions
from companion.core.ingest import Ingest
from companion.core.lexicon_learn import LexiconLearner, LexiconLearnReport
from companion.core.promises import (
    PROMISE_SAFE_SKILLS as PROMISE_SAFE_SKILLS,
)
from companion.core.promises import (
    REMINDER_LATE as REMINDER_LATE,
)
from companion.core.promises import (
    PromiseOutcome as PromiseOutcome,
)
from companion.core.promises import (
    PromiseRunner,
)
from companion.core.retrieval import Embedder, HybridRetriever, sync_vectors
from companion.core.turn import (
    IMAGE_REF_NOTE as IMAGE_REF_NOTE,
)
from companion.core.turn import (
    SILENT_MARK as SILENT_MARK,
)
from companion.core.turn import (
    TurnRunner,
    clean_reply,
)
from companion.life import Life, split_mood
from companion.life.activities import (
    LIFE_INSTRUCTIONS,
    ActivityPrep,
    ActivityResult,
    ActivityRunner,
    LifeBackend,
)
from companion.life.core import LIFE_CHANNEL
from companion.memory.events import Event
from companion.memory.index import Fact, MemoryIndex, MemoryKind
from companion.memory.layout import MemoryLayout, commit_memory, ensure_gitignore, update_manifest
from companion.memory.lexicon import LexiconBook
from companion.models.factory import (
    active_subscription_provider,
    build_embedder,
    build_gateway,
    build_life_backend,
)
from companion.models.gateway import ModelGateway
from companion.models.openai_compat import ChatMessage, ChatResult, ModelError
from companion.skills import Skill, SkillCall, SkillContext, SkillResult, Skills
from companion.skills.background import run_background
from companion.skills.base import MARKER, SkillError
from companion.skills.builtin import build_skills
from companion.skills.files import SendFile
from companion.skills.reminder import Promise, PromiseBook, Reminder, ReminderBook
from companion.skills.search import WebSearch
from companion.skills.tasks import TaskBook, TaskControl
from companion.skills.trpg import Trpg
from companion.stickers import Sticker, StickerBook, is_animated
from companion.trpg.controller import Controller as TrpgController
from companion.trpg.policy import public_event, public_memory, registry

log = logging.getLogger(__name__)

_CURSOR = "extract_cursor:"
_GREETINGS = {
    "morning": "早上，想跟{who}说声早安。",
    "night": "夜深了，想跟{who}道声晚安，别催着对方回复。",
    "check_in": "这会儿想找{who}聊两句。",
    "share": "想跟{who}分享一点自己的近况。",
}
_CHECK_IN = (
    "这次想听听对方的近况。看看私聊的时间和上下文，优先接对方亲口提过、现在适合问的事。"
    "比如早上说今天有件事，到了晚上可以随口问问进展，不预设结果。"
    "已经问过、已说完、取消了或不想聊的事就放下。没有合适的线索就轻松问候，"
    "或好奇对方这会儿在忙什么。别编前情，别把自己或别人的事安给对方。"
    "别总用同一句开场，最多问一个问题，不查岗、不催办，也不用先讲自己的事。"
    "对方说过不想被打扰就只输出【不回复】。"
)
_SELF_SHARE = (
    "从今天真实的安排、心情或做过的事里挑一个小细节，随口讲给对方听。"
    "不重复分享，不编造经历，没有合适的话就只输出【不回复】。"
)


def _said(text: str, actions: Actions) -> str:
    """记进日志的“她说了什么”：话本身，加上用声音说的、回应和戳一戳。"""
    parts = [text] if text else []
    if actions.voice:
        parts.append(f"（用语音说）{actions.voice}")
    if actions.reaction:
        parts.append(f"[给这条消息点了 {actions.reaction}]")
    if actions.poke:
        parts.append("[戳了戳对方]")
    return " ".join(parts) or "…"


_NON_STICKER_HINTS = (
    "截图",
    "帖子",
    "网页",
    "聊天记录",
    "设定图",
    "立绘",
    "三视图",
    "照片",
    "自拍",
    "海报",
    "宣传",
    "公告",
    "界面",
)


def _looks_like_sticker_desc(description: str) -> bool:
    """普通看图未带 sub_type=1 时，根据画面描述判断是否明显是日常表情包/梗图。"""
    if any(bad in description for bad in _NON_STICKER_HINTS):
        return False
    return (
        "表情包" in description
        or "梗图" in description
        or ("表情" in description and "表达" in description)
    )


def _share_note(result: ActivityResult, who: str, with_image: bool) -> str:
    """自主活动做完、想告诉主人时的说明。"""
    if result.kind == "chat_owner":
        return (
            f"（你想主动找{who}聊聊：{result.topic}（{result.why}）。"
            "自然地开个头，一两句话；不合适就只输出【不回复】。）"
        )
    if result.kind in ("write", "poem", "essay"):
        label = {"poem": "你写的小诗", "essay": "你写的随笔"}.get(result.kind, "你写的")
        detail = f"{label}：\n{result.text}\n想拿给{who}看，可以把它贴出来，再随口说一句。"
    elif with_image:
        detail = "画好了，图会跟着你的话一起发过去。"
    else:
        detail = f"你查到的：{result.text}"
    return (
        f"（你今天自己{result.title}。{detail}\n"
        f"你想随口跟{who}分享一下：用你的语气，像顺口一提，不要像汇报；"
        "不值得打扰就只输出【不回复】。）"
    )


@dataclass
class _PendingShare:
    day: str
    channel: str
    result: ActivityResult
    paths: list[Path]
    digests: list[str]


@dataclass
class Reply:
    text: str
    result: ChatResult
    bundle: ContextBundle
    event: Event
    sticker: Sticker | None = None  # 想配的表情包（已过概率与冷却）
    silent: bool = False  # 她判断这一轮不需要接话
    skill_calls: list[SkillCall] = field(default_factory=list)
    images: list[Path] = field(default_factory=list)  # 技能产出、要发给对方的图片
    files: list[Path] = field(default_factory=list)  # 要发给对方的文件（【发文件：…】）
    actions: Actions = field(default_factory=Actions)  # 表情回应、戳一戳、用声音说的话
    skill_ctx: SkillContext | None = None

    @property
    def later(self) -> list[SkillCall]:
        """要放到后台做的活（如画图、Agent 任务）。做完后：结果带 report 的用 Companion.report
        让她转述；否则用 Companion.deliver 记下并把图片发出去。"""
        return [c for c in self.skill_calls if c.later is not None]


class Companion:
    def __init__(
        self,
        config: Config,
        *,
        gateway: ModelGateway | None = None,
        embedder: Embedder | None = None,
        skills: list[Skill] | None = None,
    ) -> None:
        self.config = config
        self.name = config.persona.name
        self.lock = threading.RLock()
        self.layout = MemoryLayout(config.memory_dir)
        policy_path = registry(config.data_dir)
        self.ingest = Ingest(
            self.layout,
            event_filter=lambda e: public_event(e, policy_path),
        )
        ensure_gitignore(self.layout)
        self.people = self.ingest.people
        self.log = self.ingest.log
        self.index = MemoryIndex(
            self.layout,
            memory_filter=lambda r: public_memory(r, policy_path),
        )
        self.people.on_merge = self.index.merge_person
        self.embedder = embedder if embedder is not None else build_embedder(config)
        self.gateway = gateway if gateway is not None else build_gateway(config)
        emb_cfg = config.models.embedding
        self.life = Life(
            config=config, layout=self.layout, index=self.index, gateway=self.gateway, log=self.log
        )
        self.appearance = self.life.appearance
        self.activities = ActivityRunner(
            self._life_backend_factory(), appearance=self.appearance
        )
        self._pending_share: _PendingShare | None = None
        self.retriever = HybridRetriever(
            self.index,
            self.embedder,
            query_instruction=emb_cfg.query_instruction,
            min_cosine=emb_cfg.min_cosine,
            text_weight=config.retrieval.text_weight,
        )
        self.lexicon = LexiconBook(self.layout.lexicon_dir)
        self.context = ContextAssembler(
            persona_name=self.name,
            layout=self.layout,
            index=self.index,
            retriever=self.retriever,
            people=self.people,
            log=self.log,
            config=config.retrieval,
            life=self.life,
            qq=config.qq,
            lexicon=self.lexicon,
            lexicon_cfg=config.lexicon,
        )
        self.extractor = SessionExtractor(
            persona_name=self.name, gateway=self.gateway, index=self.index, people=self.people
        )
        self.media = media.MediaStore(
            self.layout.media_dir,
            max_side=config.vision.max_side,
            max_bytes=config.vision.max_bytes,
        )
        self.stickers = StickerBook(
            self.layout.root / "stickers", capacity=config.stickers.capacity
        )
        self._last_sticker: dict[str, datetime] = {}
        self._rng = random.Random()
        self.reminders: PromiseBook = ReminderBook(config.data_dir / "reminders.json")
        self.trpg = TrpgController(config)
        if skills is None:
            skills = build_skills(
                config,
                self.gateway,
                self.reminders,
                self.log,
                self.media,
                people=self.people,
                appearance=self.appearance,
                active_campaign=self.trpg.active,
            )
        self.tasks = TaskBook(config.data_dir / "run" / "tasks.json")
        self.background_gateway_factory = lambda: build_gateway(self.config, task_mode=True)
        self.skills = Skills(skills, config.skills, config.data_dir / "skills.jsonl", self.tasks)
        # 放在最前面：已有的主人助手或群沙箱仍优先处理它们允许场合的【任务】。
        self.skills.all.insert(0, TaskControl(self.tasks, self._background_work, self._resume_task))
        self.lexicon_learner = LexiconLearner(
            persona_name=self.name,
            gateway=self.gateway,
            book=self.lexicon,
            people=self.people,
            config=config.lexicon,
            search_fn=self._lexicon_search,
        )
        self.trpg.person_resolver = lambda account: self.people.ensure("qq", account)
        self.trpg.narrator.persona_provider = lambda: (
            "\n".join(
                self.context._read_self(name)[:400]
                for name in ("seed.md", "identity.md", "style.md")
            )
            + "\n"
            + _STYLE_RULES
        )
        self.skills.all.append(Trpg(self.trpg))
        self._turn_runner = TurnRunner(self)
        self._promise_runner = PromiseRunner(self)

    def _background_work(self, task: str, ctx: SkillContext) -> SkillResult:
        return run_background(
            task,
            ctx,
            self.config,
            self.tasks,
            self.background_gateway_factory,
            lambda gateway: [
                *build_skills(
                    self.config,
                    gateway,
                    self.reminders,
                    self.log,
                    self.media,
                    people=self.people,
                    appearance=self.appearance,
                    active_campaign=self.trpg.active,
                ),
                Trpg(self.trpg),
            ],
        )

    def refresh_outfit_sheet(self, now: datetime | None = None) -> Path | None:
        """若穿搭描述变化且已有人物基础设定图，自动重生成当前服装设定图。"""
        return self.activities.refresh_outfit(now=now)

    def _resume_task(self, row: dict, ctx: SkillContext) -> SkillResult:
        skill = next((s for s in self.skills.available(ctx) if s.name == row["skill"]), None)
        if skill is None:
            raise SkillError("原任务使用的功能当前不可用，不能继续")
        return skill.run(row["marker"], row["arg"], ctx)

    def close(self) -> None:
        self.trpg.close()
        self.activities.close()
        self.skills.close()
        self.gateway.close()
        close = getattr(self.embedder, "close", None)
        if close:
            close()
        self.index.close()

    def __enter__(self) -> Companion:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- 对话 ----

    def reply(
        self,
        *,
        body: str,
        channel: str,
        account: str,
        text: str,
        display_name: str | None = None,
        platform: str | None = None,
        now: datetime | None = None,
        on_interim: Callable[[str], None] | None = None,
        ask: Callable[[str], bool] | None = None,
    ) -> Reply:
        """记录对方的话，组装上下文，生成并记录白璎的回复（本地命令行：当作主人私聊）。

        on_interim：她先说的话、后台任务进度；ask：后台任务请求批准时问主人。"""
        incoming = self.ingest.record(
            body=body,
            channel=channel,
            kind="message",
            account=account,
            content=text,
            platform=platform,
            display_name=display_name,
            ts=now,
        )
        assert incoming.actor.person_id is not None
        ctx = SkillContext(body, channel, incoming.actor.person_id, private=True, owner=True,
                           now=now, notify=on_interim, ask=ask)  # fmt: skip
        return self.respond(incoming, now=now, skill_ctx=ctx, on_interim=on_interim)

    def respond(
        self,
        incoming: Event,
        now: datetime | None = None,
        *,
        mode: str = "required",
        batch: list[Event] | None = None,
        skill_ctx: SkillContext | None = None,
        on_interim: Callable[[str], None] | None = None,
    ) -> Reply:
        """对一条（或接连几条合并成的一轮）已经记下的消息作出回复。

        mode：required = 被直接叫到，一般要回；optional = 可以不接；
              strict = 不是冲她来的，更倾向不接。
        她判断不需要接话时会输出【不回复】，此时返回 silent=True，不记录也不发送。
        skill_ctx：这个场合能用哪些技能（None = 不用技能）。她用技能前先说的话
        （如“我查一下”）会记下来并交给 on_interim 立刻发出去。
        """
        assert incoming.actor.person_id is not None
        body, channel = incoming.body, incoming.channel
        query = "\n".join(e.content for e in batch) if batch else incoming.content
        sticker_cfg = self.config.stickers
        emotions = (
            self.stickers.emotions()
            if sticker_cfg.enabled and len(self.stickers) >= sticker_cfg.min_library
            else []
        )
        if skill_ctx is not None:
            skill_ctx.query = query
        use_native = bool(
            skill_ctx is not None and self.config.models.subscription.native_tools
        )
        skill_prompt, skill_notes = self.skills.prompt_parts(skill_ctx)
        session_skill_prompt, session_skill_notes = self.skills.session_prompt_parts(
            skill_ctx, native_tools=use_native
        )
        bundle = self.context.build(
            person_id=incoming.actor.person_id,
            body=body,
            channel=channel,
            query=query,
            now=now,
            sticker_emotions=emotions,
            reply_mode=mode,
            extra_sections=[skill_prompt] if skill_prompt else None,
            dynamic_sections=skill_notes,
            session_extra_sections=[session_skill_prompt] if session_skill_prompt else [],
            session_dynamic_sections=session_skill_notes,
            show_image_refs=self.skills.can_use("看图", skill_ctx),
        )
        result, calls = self._chat_with_skills(bundle, skill_ctx, on_interim)
        cleaned = clean_reply(
            result.text,
            strip_markers=self.skills.strip_markers,
            take_mood=lambda t: self._take_mood(t, channel, incoming.actor.person_id, now),
            strip_image_ref=True,
            clear_on_silent=True,
        )
        text, wanted, actions = cleaned.text, cleaned.wanted_sticker, cleaned.actions
        images = [p for c in calls for p in c.images]
        files = [p for c in calls for p in c.files]
        sticker_only = not (text.strip() or actions or images or files)
        sticker = (
            self._choose_sticker(channel, wanted, now, force_prob=sticker_only)
            if wanted and emotions
            else None
        )
        if not images and not files and not actions and not text.strip() and sticker is None:
            return Reply("", result, bundle, incoming, None, silent=True, skill_calls=calls,
                         skill_ctx=skill_ctx)  # fmt: skip
        text = text.strip()
        self.context.mark_recalled(bundle, now=now)
        meta: dict[str, object] = {
            "backend": result.backend,
            "model": result.model,
            "recalled": [f"{r.kind}:{r.memory_id}" for r in bundle.recalled],
        }
        if calls:
            meta["skills"] = [{"skill": c.skill, "arg": c.arg[:200], "ok": c.ok} for c in calls]
            if any(c.skill == "trpg" for c in calls):
                meta["fiction"] = True
        if not text and not actions and sticker is not None:
            event = self._record_sticker(body, channel, sticker, now, extra_meta=meta)
            self.gateway.note_response(result, event.id)
        else:
            event = self.ingest.record_self(
                body=body, channel=channel, content=_said(text, actions), ts=now, meta=meta
            )
            self.gateway.note_response(result, event.id)
            if sticker is not None:
                self._record_sticker(body, channel, sticker, now)
        self._record_sent_images(body, channel, images, now)
        self._record_files(body, channel, files, now)
        if calls and self.config.lexicon.enabled:
            self._learn_from_live_search(calls, query, channel, [incoming.id, event.id], now)
        return Reply(text, result, bundle, event, sticker, skill_calls=calls, images=images,
                     files=files, skill_ctx=skill_ctx, actions=actions)  # fmt: skip

    def _chat_with_skills(
        self,
        bundle: ContextBundle,
        ctx: SkillContext | None,
        on_interim: Callable[[str], None] | None,
    ) -> tuple[ChatResult, list[SkillCall]]:
        """生成回复；她写了技能标记就执行，把结果交回给她，直到她给出最终回复。"""
        return self._turn_runner.chat_with_skills(bundle, ctx, on_interim)

    def deliver(
        self, body: str, channel: str, result: SkillResult, now: datetime | None = None
    ) -> list[Path]:
        """后台技能做完了：把图片存进图片库、记成她发的消息，返回要发出去的图片路径。"""
        if not result.ok:
            return []
        paths, digests = [], []
        animated = False
        for image in result.images:
            try:
                stored = self.media.save(image.read_bytes())
            except (OSError, media.MediaError) as e:
                log.warning("保存技能图片失败：%s", e)
                continue
            # 动图要发原图才会动；静态图发压缩过的，省流量
            gif = image.suffix.lower() == ".gif"
            animated = animated or gif
            paths.append(
                (self.media.original_for(stored.digest) or stored.path) if gif else stored.path
            )
            digests.append(stored.digest)
        if digests:
            what = "动图" if animated else "图"
            self.ingest.record_self(
                body=body,
                channel=channel,
                content=f"[我画的{what}{result.note}：{media.clean(result.text)}]",
                ts=now,
                meta={"images": digests},
            )
        return paths

    def report(
        self, ctx: SkillContext, skill_name: str, result: SkillResult
    ) -> tuple[str, list[Path]]:
        """后台任务做完了：让她用自己的话把结果告诉对方，记下并返回（这句话，要一起发的文件）。

        这个场合能发文件时，她可以在话里写【发文件：路径】把产出的文件直接发过去。"""
        label = next((s.label for s in self.skills.all if s.name == skill_name), skill_name)
        bundle = self.context.build(
            person_id=ctx.person_id,
            body=ctx.body,
            channel=ctx.channel,
            query=result.text[:300],
            reminder=False,
        )
        done = "完成了" if result.ok else "没有完成"
        note = (
            f"【{label}{done}】\n{result.text[: self.config.skills.max_result_chars]}\n\n"
            "这是你之前交给后台的任务的结果，不是对方说的话。请用你自己的话简洁地告诉对方："
            "说重点和产出文件在哪；没做成就说明原因。不要编造结果里没有的内容。"
        )
        sender = self._file_sender(ctx)
        if sender is not None:
            note += (
                "\n如果对方用得上产出的文件，可以在话里单独写【发文件：工作文件夹里的路径】"
                f"直接发过去（{self.config.skills.files.max_mb:g} MB 以内）。"
            )
        files: list[Path] = []
        base = [m for m in bundle.messages if m.role == "system" or m.event_id is not None]
        group_prefer = self._group_prefer(ctx)
        try:
            answer = self.gateway.chat(
                [*base, ChatMessage("skill", note)],
                **({"prefer": group_prefer} if group_prefer is not None else {}),
            )
            files = self._files_in(answer.text, sender, ctx)
            cleaned = clean_reply(
                answer.text,
                strip_markers=self.skills.strip_markers,
                take_mood=lambda t: self._take_mood(t, ctx.channel, ctx.person_id, None),
                strip_image_ref=False,
            )
            text = cleaned.text
        except ModelError as e:
            log.warning("转述任务结果失败：%s", e)
            text = ""
        text = text or f"{label}{done}：{result.text[:400]}"
        self.ingest.record_self(
            body=ctx.body, channel=ctx.channel, content=text, meta={"report": skill_name}
        )
        self._record_files(ctx.body, ctx.channel, files, None)
        return text, files

    def _file_sender(self, ctx: SkillContext) -> SendFile | None:
        skill = next((s for s in self.skills.available(ctx) if isinstance(s, SendFile)), None)
        return skill

    def _files_in(self, text: str, sender: SendFile | None, ctx: SkillContext) -> list[Path]:
        """她话里的【发文件：…】：这个场合能发、大小合适的才发。"""
        if sender is None:
            return []
        files = []
        for match in MARKER.finditer(text):
            if match.group(1) in sender.markers and match.group(2):
                try:
                    files.append(sender.resolve(match.group(2), ctx))
                except SkillError as e:
                    log.info("没发文件：%s", e)
        return list(dict.fromkeys(files))

    def _record_sent_images(
        self, body: str, channel: str, images: list[Path], now: datetime | None
    ) -> None:
        for path in images:
            name = path.name.split(".orig.")[0][:8] if ".orig." in path.name else path.name
            self.ingest.record_self(
                body=body, channel=channel, content=f"[我发的图：{name}]", ts=now,
                meta={"file": str(path)},
            )  # fmt: skip

    def _record_files(
        self, body: str, channel: str, files: list[Path], now: datetime | None
    ) -> None:
        for path in files:
            self.ingest.record_self(
                body=body, channel=channel, content=f"[我发的文件：{path.name}]", ts=now,
                meta={"file": str(path)},
            )  # fmt: skip

    # ---- 主动开口（只在主人私聊里） ----

    def greet(
        self, *, person_id: str, body: str, channel: str, kind: str, now: datetime | None = None
    ) -> Reply | None:
        """早晚安也可以关心对方，或顺带说说自己的事。"""
        now = now or datetime.now(UTC)
        share = kind == "share" or (
            kind in ("morning", "night") and self.life.owner.share_self(channel, now, kind)
        )
        note = _GREETINGS[kind].format(who=self._display(person_id)) + (
            _SELF_SHARE if share else _CHECK_IN
        )
        return self.initiate(
            person_id=person_id, body=body, channel=channel, kind=kind, note=note, now=now
        )

    def owner_chat(
        self, person_id: str, channel: str, now: datetime
    ) -> tuple[Reply | None, list[Path]]:
        """一次只开一个话头。活动完成不触发发送，等随机抽中分享时再拿出来。"""
        policy = self.life.owner
        kind = policy.greeting_due(person_id, channel, now) or policy.chat_due(
            person_id, channel, now
        )
        if not kind:
            return None, []
        if kind == "share" and self._has_share(channel, now):
            pending, self._pending_share = self._pending_share, None
            assert pending is not None
            return self._share_activity(pending, person_id, "qq", now)
        return self.greet(
            person_id=person_id, body="qq", channel=channel, kind=kind, now=now
        ), []

    def _has_share(self, channel: str, now: datetime) -> bool:
        pending = self._pending_share
        return bool(
            pending and pending.channel == channel and pending.day == self.life.days.key(now)
        )

    def initiate(
        self,
        *,
        person_id: str,
        body: str,
        channel: str,
        kind: str,
        note: str,
        topic: str = "",
        now: datetime | None = None,
    ) -> Reply | None:
        """她主动说一句（早晚安、分享）。她觉得不合适打扰、或生成失败时返回 None，记为跳过。"""
        now = now or datetime.now(UTC)
        cfg = self.config.stickers
        emotions = (
            self.stickers.emotions()
            if cfg.enabled and len(self.stickers) >= cfg.min_library
            else []
        )
        bundle = self.context.build(
            person_id=person_id,
            body=body,
            channel=channel,
            query=topic or note,
            now=now,
            sticker_emotions=emotions,
            reply_mode="initiative",
            initiative=note,
        )
        try:
            result = self.gateway.chat(bundle.messages, purpose="initiative")
        except ModelError as e:
            log.warning("主动开口失败：%s", e)
            self.life.owner.record(now, kind, "", skipped=True)
            return None
        cleaned = clean_reply(
            result.text,
            strip_markers=self.skills.strip_markers,
            take_mood=lambda t: self._take_mood(t, channel, person_id, now),
            strip_image_ref=False,
        )
        text, wanted, actions = cleaned.text, cleaned.wanted_sticker, cleaned.actions
        actions.reaction, actions.poke = None, False  # 主动开口时没有可回应、可戳的消息
        if cleaned.silent or not (text.strip() or actions.voice):
            log.info("想主动找 %s（%s），想了想没开口", self._display(person_id), kind)
            self.life.owner.record(now, kind, "", skipped=True)
            return None
        sticker = self._choose_sticker(channel, wanted, now) if wanted and emotions else None
        meta = {"proactive": kind, "backend": result.backend, "model": result.model}
        said = _said(text, actions)
        event = self.ingest.record_self(body=body, channel=channel, content=said, ts=now, meta=meta)
        if sticker is not None:
            self._record_sticker(body, channel, sticker, now)
        self.life.owner.record(now, kind, said)
        return Reply(text, result, bundle, event, sticker, actions=actions)

    # ---- 约定与提醒 ----

    def remind_text(self, reminder: Reminder, now: datetime) -> tuple[str, Sticker | None]:
        """到点了：让她用自己的话提醒。这时还没发出去，发成功后再调 promise_sent 记下。"""
        return self._promise_runner.remind_text(reminder, now)

    def reminder_sent(
        self, reminder: Reminder, text: str, sticker: Sticker | None, now: datetime
    ) -> None:
        """提醒发出去了：记成她说的话，一次性的提醒就此结束，重复的排到下一次。"""
        self.promise_sent(
            reminder,
            PromiseOutcome(ok=True, text=text, sticker=sticker, summary=text[:80]),
            now,
        )

    def fulfill_promise(self, promise: Promise, now: datetime) -> PromiseOutcome:
        """执行一条到点的约定或提醒：口头提醒走快速通道，行动约定可调用受控技能完成产物。"""
        return self._promise_runner.fulfill_promise(promise, now)

    def _fulfill_action_promise(self, promise: Promise, now: datetime) -> PromiseOutcome:
        return self._promise_runner._fulfill_action_promise(promise, now)

    def _save_promise_images(self, result: SkillResult) -> list[Path]:
        return self._promise_runner._save_promise_images(result)

    def promise_sent(self, promise: Promise, outcome: PromiseOutcome, now: datetime) -> None:
        """约定已履行（并发出通知或静默落盘）：记录事件、生活轨迹并推进到下一周期。"""
        self._promise_runner.promise_sent(promise, outcome, now)

    # ---- 额度充足时的自主活动 ----

    def prepare_activity(
        self,
        now: datetime | None = None,
        *,
        owner_id: str | None = None,
        owner_channel: str | None = None,
        scheduled: bool = False,
    ) -> ActivityPrep | None:
        """该不该现在做点自己的事；该做就返回挑事情的材料（交给 activities.perform 在后台做）。"""
        if not self.activities.available:
            return None
        now = now or datetime.now(UTC)
        owner_ok = False
        if scheduled and owner_channel:
            policy = self.life.owner
            if self._has_share(owner_channel, now) or not any(
                t > now and policy.share_self(owner_channel, t, "chat")
                for t in policy.chat_times(owner_channel, now)
            ):
                # 已有素材或今天没有分享机会。允许独处时仍能做自己的事。
                owner_channel = None
        if owner_id and owner_channel:
            owner_ok = self.life.owner.can_share(owner_id, owner_channel, now)[0]
        return self.life.prepare_activity(
            now, owner_name=self._display(owner_id) if owner_id else None, owner_ok=owner_ok
        )

    def finish_activity(
        self,
        result: ActivityResult | None,
        now: datetime | None = None,
        *,
        owner_id: str | None = None,
        owner_channel: str | None = None,
        body: str = "qq",
        defer_share: bool = False,
    ) -> tuple[Reply | None, list[Path]]:
        """记下做完的事（生活记录、记忆、心情）；值得分享且不打扰时，主动告诉主人。
        返回（要发给主人的话，要一起发的图片）。"""
        now = now or datetime.now(UTC)
        self.life.activity_done(now)
        if result is None or result.kind == "rest":
            return None, []
        digests: list[str] = []
        paths: list[Path] = []
        if result.image is not None:
            try:
                stored = self.media.save(result.image.read_bytes())
                digests, paths = [stored.digest], [stored.path]
            except (OSError, media.MediaError) as e:
                log.warning("保存自己画的图失败：%s", e)
        self.life.record_activity(result, now, image=digests[0] if digests else None)
        meta: dict[str, object] = {"activity": result.kind, "topic": result.topic}
        if digests:
            meta["images"] = digests
        if result.sources:
            meta["sources"] = result.sources
        self.ingest.record_self(
            body="life",
            channel=LIFE_CHANNEL,
            kind="action",
            content=f"[{result.title}] {result.text}".strip()[:800],
            ts=now,
            meta=meta,
        )
        if result.mood is not None:
            self.life.note_mood(*result.mood, channel=LIFE_CHANNEL, person_id=None, now=now)
        if not (result.share and owner_id and owner_channel):
            return None, []
        pending = _PendingShare(self.life.days.key(now), owner_channel, result, paths, digests)
        if defer_share:
            self._pending_share = pending
            return None, []
        return self._share_activity(pending, owner_id, body, now)

    def _share_activity(
        self, pending: _PendingShare, owner_id: str, body: str, now: datetime
    ) -> tuple[Reply | None, list[Path]]:
        result, owner_channel = pending.result, pending.channel
        paths, digests = pending.paths, pending.digests
        ok, why = self.life.owner.can_share(owner_id, owner_channel, now)
        if not ok:
            log.info("想跟主人分享“%s”，但先不打扰：%s", result.title, why)
            return None, []
        reply = self.initiate(
            person_id=owner_id,
            body=body,
            channel=owner_channel,
            kind="chat_owner" if result.kind == "chat_owner" else "share",
            note=_share_note(result, self._display(owner_id), bool(paths)),
            topic=result.topic,
            now=now,
        )
        if reply is None or not paths:
            return reply, []
        self.ingest.record_self(
            body=body,
            channel=owner_channel,
            content=f"[我画的图：{result.topic}]",
            ts=now,
            meta={"images": digests},
        )
        return reply, paths

    def _group_prefer(self, ctx: SkillContext | None) -> str | None:
        if ctx is None or ctx.private:
            return None
        setting = self.config.models.subscription.group_chat_backend
        return setting if setting != "auto" else None

    def _life_backend_factory(self) -> Callable[[], LifeBackend] | None:
        """做自主活动用的独立订阅进程（能联网搜索、能画图）；没有订阅就没有自主活动，支持主备互备。"""
        if self.gateway.subscription is None and self.gateway.backup_subscription is None:
            return None
        timeout = self.config.life.activities.timeout_seconds

        def make() -> LifeBackend:
            chosen = active_subscription_provider(self.config, self.gateway)
            return build_life_backend(
                self.config,
                chosen,
                persona_name=self.name,
                instructions=LIFE_INSTRUCTIONS,
                timeout=timeout,
            )

        return make

    def _record_sticker(
        self,
        body: str,
        channel: str,
        sticker: Sticker,
        now: datetime | None,
        *,
        extra_meta: dict[str, object] | None = None,
    ) -> Event:
        meta = dict(extra_meta or {})
        meta.update({"sticker": sticker.digest, "emotion": sticker.emotion})
        return self.ingest.record_self(
            body=body,
            channel=channel,
            content=f"[表情包：{sticker.description}]",
            ts=now,
            meta=meta,
        )

    def _take_mood(
        self, text: str, channel: str, person_id: str | None, now: datetime | None
    ) -> str:
        """拿掉回复里的【心情：…】；写了就记下她的心情变化（沉默时也算）。"""
        text, mood = split_mood(text)
        if mood is not None:
            self.life.note_mood(*mood, channel=channel, person_id=person_id, now=now)
        return text

    def _choose_sticker(
        self,
        channel: str,
        emotion: str,
        now: datetime | None,
        *,
        force_prob: bool = False,
    ) -> Sticker | None:
        cfg = self.config.stickers
        now = now or datetime.now(UTC)
        with self.lock:
            last = self._last_sticker.get(channel)
            if last is not None and (now - last).total_seconds() < cfg.min_interval_seconds:
                return None
            if not force_prob and self._rng.random() >= cfg.send_probability:
                return None
            sticker = self.stickers.pick(emotion, embed=self._embed_quietly, rng=self._rng)
            if sticker is not None:
                self._last_sticker[channel] = now
                self.stickers.mark_used(sticker.digest, now)
            return sticker

    def _embed_quietly(self, texts: list[str]):
        try:
            return self.embedder.embed(texts)
        except ModelError:
            return None

    def observe(
        self,
        *,
        body: str,
        channel: str,
        account: str,
        text: str,
        display_name: str | None = None,
        platform: str | None = None,
        now: datetime | None = None,
        meta: dict[str, object] | None = None,
    ) -> Event:
        """只记下来、不回复（如群里别人之间的聊天）。"""
        return self.ingest.record(
            body=body,
            channel=channel,
            kind="message",
            account=account,
            content=text,
            platform=platform,
            display_name=display_name,
            ts=now,
            meta=dict(meta or {}),
        )

    # ---- “记住这个”与“忘掉这件事” ----

    def remember(self, source: Event, note: str, now: datetime | None = None) -> Fact:
        """立刻记下并钉住一条内容，不等会话结束、也不参与遗忘。"""
        assert source.actor.person_id is not None
        pid = self.people.canonical(source.actor.person_id)
        who = self._display(pid)
        fact = Fact(
            subject=pid,
            predicate="asked_to_remember",
            statement=f"{who}让我记住：{note}",
            valid_from=source.ts,
            event_ids=[source.id],
            confidence=1.0,
            importance=1.0,
            pinned=True,
            channel=source.channel,
        )
        self.index.add_fact(fact, now=now)
        self.sync_vectors()
        return fact

    def forget_candidates(
        self, person_id: str, keyword: str, limit: int = 5
    ) -> list[tuple[MemoryKind, str, str]]:
        """和某人有关、与关键词相关的记忆，供 ta 挑选要忘掉的。"""
        pid = self.people.canonical(person_id)
        out: list[tuple[MemoryKind, str, str]] = []
        for c in self.retriever.search(keyword, person_id=pid, limit=limit * 2, text_weight=0.5):
            text = self.index.text_of(c.kind, c.memory_id)
            if c.in_text or (c.cosine is not None and c.cosine >= self.retriever.min_cosine):
                out.append((c.kind, c.memory_id, text))
            if len(out) >= limit:
                break
        return out

    def forget(self, items: list[tuple[MemoryKind, str]]) -> tuple[int, int]:
        """彻底删除记忆及其出处消息；出处消息还支撑着的其他记忆一并删除。返回（记忆数，消息数）。"""
        with self.lock:
            to_delete: set[tuple[MemoryKind, str]] = set()
            frontier = list(items)
            event_ids: set[str] = set()
            while frontier:
                batch = [pair for pair in frontier if pair not in to_delete]
                frontier = []
                if not batch:
                    break
                for kind, mid in batch:
                    to_delete.add((kind, mid))
                    try:
                        event_ids |= set(self.index.delete(kind, mid))
                    except KeyError:
                        continue
                if event_ids:
                    for kind, mid in self.index.memories_from_events(event_ids):
                        if (kind, mid) not in to_delete:
                            frontier.append((kind, mid))
            removed = self.log.redact(event_ids)
            self.lexicon.redact_events(event_ids)
            # 旧上下文/压缩摘要可能仍带被遗忘内容，不再复用这些线程。
            self.gateway.rotate_chat_sessions("forget")
            self._drop_orphan_images(removed)
            commit_memory(self.layout, self.name, f"按要求忘掉了 {len(to_delete)} 条记忆")
            return len(to_delete), len(removed)

    # ---- 图片 ----

    def look(
        self, data: bytes, *, sticker: bool = False, person_id: str | None = None
    ) -> tuple[str, str]:
        """保存并让主模型看一张图，返回（描述，图片哈希）。

        表情包（含未标 sub_type=1 的动图或明显表情包/梗图）会判断情绪与是否适合收藏；
        适合的收进表情包库（群聊私聊共用）。
        """
        stored = self.media.save(data)
        stickers_on = self.config.stickers.enabled
        original = self.media.original_for(stored.digest) if stickers_on else None
        if stickers_on:
            known = self.stickers.get(stored.digest)
            if known is not None:  # 收藏过的表情即使本次未带 sub_type=1 也直接复用
                self.stickers.add(
                    stored.path,
                    stored.digest,
                    known.description,
                    known.emotion,
                    person_id,
                    original=original,
                )
                return known.description, stored.digest
        is_sticker_candidate = sticker or (
            stickers_on and original is not None and is_animated(original)
        )
        if is_sticker_candidate and stickers_on:
            description, emotion, usable = media.describe_sticker(self.gateway, stored.path)
            log.info("看表情包（%s，%s）：%s", emotion, "收藏" if usable else "不收藏", description)
            if usable:
                self.stickers.add(
                    stored.path, stored.digest, description, emotion, person_id, original=original
                )
            return description, stored.digest
        description, backend = media.describe(self.gateway, stored.path)
        log.info("看图（%s）：%s", backend, description)
        if stickers_on and _looks_like_sticker_desc(description):
            try:
                s_desc, emotion, usable = media.describe_sticker(self.gateway, stored.path)
            except ModelError as e:
                log.debug("静态表情包补判失败：%s", e)
            else:
                log.info(
                    "补判表情包（%s，%s）：%s", emotion, "收藏" if usable else "不收藏", s_desc
                )
                if usable:
                    self.stickers.add(
                        stored.path, stored.digest, s_desc, emotion, person_id, original=original
                    )
                return s_desc or description, stored.digest
        return description, stored.digest

    def _drop_orphan_images(self, removed: list[Event]) -> None:
        """被删除的消息里的图片，如果没有别的消息还在用，就一起删掉。"""
        digests = {d for e in removed for d in e.meta.get("images", [])}
        if not digests:
            return
        still_used = {d for e in self.log.iter_events() for d in e.meta.get("images", [])}
        for digest in digests - still_used:
            self.media.delete(digest)

    def _display(self, person_id: str) -> str:
        person = self.people.get(person_id)
        return person.names[0] if person and person.names else person_id

    # ---- 整理记忆 ----

    def rotate_chat_sessions(self, reason: str) -> int:
        """仅在原始事件已整理后由维护/停止流程调用；不影响后台任务线程。"""
        n = self.gateway.rotate_chat_sessions(reason)
        if n:
            log.info("聊天线程已轮换（%s）：%d 个，下次聊天按需创建", reason, n)
        return n

    def extract_pending(
        self, *, channel: str | None = None, force: bool = False, now: datetime | None = None
    ) -> list[Extraction]:
        """把已经结束的会话抽取成记忆。`force` 时不等空闲，立刻整理（如退出命令行时）。"""
        now = now or datetime.now(UTC)
        idle = timedelta(minutes=self.config.retrieval.session_idle_minutes)
        by_channel: dict[str, list[Event]] = {}
        from companion.trpg.policy import is_fiction, registry

        reg = registry(self.config.data_dir)
        since: datetime | None = None
        if channel is not None:
            raw_cur = self.index.get_meta(_CURSOR + channel)
            if raw_cur:
                with contextlib.suppress(ValueError, KeyError, TypeError):
                    since = datetime.fromisoformat(json.loads(raw_cur)["ts"]) - timedelta(minutes=1)
        for e in self.log.iter_events(since=since):
            if is_fiction(e, reg):
                continue  # 团状态不抽成现实人物事实；公开团经历仍可跨聊天按来源回忆。
            if channel is not None and e.channel != channel:
                continue
            by_channel.setdefault(e.channel, []).append(e)

        results: list[Extraction] = []
        lexicon_observed = False
        for ch, events in by_channel.items():
            events.sort(key=lambda e: e.ts)  # 看图会让写入顺序略晚于发生顺序
            pending = self._after_cursor(ch, events)
            for session in split_sessions(pending, idle):
                if not force and not ended(session, idle, now):
                    break
                # 日切会强制整理仍活跃的会话；按事件边界分批，失败可从已提交游标续做。
                for part in self._extraction_batches(session):
                    extraction = self.extractor.extract(part)
                    self._store(extraction)
                    self._set_cursor(ch, part[-1])
                    results.append(extraction)
                    if self.config.lexicon.enabled and self.config.lexicon.extract_on_idle:
                        if self._observe_lexicon_safe(part, now=now):
                            lexicon_observed = True
        if lexicon_observed:
            self._resolve_lexicon_safe(now=now)
        if results:
            self.sync_vectors()
            commit_memory(
                self.layout,
                self.name,
                f"整理记忆：{len(results)} 段会话（{now.astimezone():%m-%d %H:%M}）",
            )
        return results

    # ---- 黑话与梗词典学习 ----

    def _lexicon_search(self, query: str) -> tuple[str, list[str]]:
        search_skill = next((s for s in self.skills.all if isinstance(s, WebSearch)), None)
        if search_skill is None or not search_skill.enabled():
            raise SkillError("联网搜索未启用或缺少 DeepSeek API key")
        return search_skill.lookup(query)

    def _learn_from_live_search(
        self,
        calls: list[SkillCall],
        user_query: str,
        channel: str,
        event_ids: list[str],
        now: datetime | None,
    ) -> None:
        for call in calls:
            if call.skill != "search" or call.marker != "搜索" or not call.ok:
                continue
            if not call.result_text:
                continue
            try:
                self.lexicon_learner.learn_from_live_search(
                    user_query=user_query,
                    search_query=call.arg,
                    search_result=call.result_text,
                    channel=channel,
                    event_ids=event_ids,
                    now=now,
                )
            except ModelError as e:
                log.warning("实时查梗沉淀词典失败：%s", e)

    def _observe_lexicon_safe(self, events: list[Event], *, now: datetime) -> bool:
        try:
            rep = self.lexicon_learner.observe_session(events, now=now)
            return rep.batches > 0
        except ModelError as e:
            log.warning("后台观察群聊黑话失败：%s", e)
            return False

    def _resolve_lexicon_safe(self, *, now: datetime) -> LexiconLearnReport | None:
        try:
            return self.lexicon_learner.resolve_candidates(now=now)
        except (ModelError, SkillError) as e:
            log.warning("后台核验黑话候选失败：%s", e)
            return None

    def backfill_lexicon(
        self,
        *,
        channel: str | None = None,
        max_searches: int = 30,
        min_seen: int = 1,
        now: datetime | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> LexiconLearnReport:
        """从历史群聊事件日志中一次性总结黑话与梗，并通过 DeepSeek Search 查明全网梗。"""
        now = now or datetime.now(UTC)
        from companion.trpg.policy import is_fiction, registry

        reg = registry(self.config.data_dir)
        events = [e for e in self.log.iter_events() if not is_fiction(e, reg)]
        report = self.lexicon_learner.backfill_groups(
            events,
            channel=channel,
            now=now,
            max_searches=max_searches,
            min_seen=min_seen,
            progress=progress,
        )
        if report.observed_new or report.activated:
            commit_memory(
                self.layout,
                self.name,
                f"整理黑话词典：新增 {report.observed_new} 候选，生效 {len(report.activated)} 条",
            )
        return report

    @staticmethod
    def _extraction_batches(events: list[Event]) -> list[list[Event]]:
        batches: list[list[Event]] = []
        current: list[Event] = []
        chars = 0
        for event in events:
            size = len(event.content)
            if current and (chars + size > 24000 or len(current) >= 60):
                batches.append(current)
                current, chars = [], 0
            current.append(event)
            chars += size
        if current:
            batches.append(current)
        return batches

    def sync_vectors(self) -> int:
        try:
            n = sync_vectors(self.index, self.embedder, self.config.models.embedding.batch_size)
        except ModelError as e:
            log.warning("向量暂时无法更新（关键词检索仍可用）：%s", e)
            return 0
        update_manifest(self.layout, embedding_model=self.embedder.model)
        return n

    def _store(self, extraction: Extraction) -> None:
        if extraction.episode is not None:
            self.index.add_episode(extraction.episode)
        for fact, supersedes in extraction.facts:
            self.index.add_fact(fact, supersedes=supersedes)
        # 人物事实或经历更新后，持久会话会在下一轮通过 state@person:<id> 增量推送最新事实，
        # 不再在日间空闲抽取时清空整天的聊天线程。

    def _after_cursor(self, channel: str, events: list[Event]) -> list[Event]:
        raw = self.index.get_meta(_CURSOR + channel)
        if raw is None:
            return events
        cursor = json.loads(raw)
        ids = [e.id for e in events]
        if cursor["id"] in ids:
            return events[ids.index(cursor["id"]) + 1 :]
        cut = datetime.fromisoformat(cursor["ts"])
        return [e for e in events if e.ts > cut]

    def _set_cursor(self, channel: str, last: Event) -> None:
        self.index.set_meta(
            _CURSOR + channel, json.dumps({"id": last.id, "ts": last.ts.isoformat()})
        )
