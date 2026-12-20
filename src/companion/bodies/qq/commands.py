"""QQ 指令处理器（/记住、/忘掉、/记梗、/绑定、/任务、/掷骰 等，从 QQBot 拆分）。"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from companion.memory.events import Event
from companion.memory.people import PeopleError
from companion.skills import SkillContext, SkillError
from companion.skills.dice import HELP as DICE_HELP
from companion.skills.dice import Dice
from companion.skills.tasks import TaskControl

if TYPE_CHECKING:
    from companion.bodies.qq.bot import QQBot, Source


class QQCommandHandler:
    """封装 QQ 文本斜杠指令与骰子指令的执行逻辑。"""

    def __init__(self, bot: QQBot) -> None:
        self.bot = bot

    async def dice_command(self, src: Source, marker: str, arg: str) -> None:
        bot = self.bot
        scope = SkillContext("qq", src.channel, "", src.message_type == "private", False)
        if not await bot._trpg_call(bot.c.trpg.active, scope):
            return
        # 在抽样前执行原有发言频率限制；暂停时不暗中掷骰、不积攒待重投结果。
        if not bot._can_send():
            return
        bot._sent_times.append(bot.now())
        if marker == "骰子帮助":
            await bot._send(src, DICE_HELP, reply_to=src.message_id)
            return
        if not bot.c.config.skills.enabled or not bot.c.config.skills.dice.enabled:
            await bot._send(src, "骰子功能或技能总开关已关闭。", reply_to=src.message_id)
            return
        dice = next((s for s in bot.c.skills.all if isinstance(s, Dice)), None)
        if dice is None:
            await bot._send(src, "当前未加载骰子技能。", reply_to=src.message_id)
            return
        pid = await bot._call(bot.c.people.ensure, "qq", src.user_id, src.name)
        ctx = SkillContext(
            "qq",
            src.channel,
            pid,
            src.message_type == "private",
            src.user_id in bot.cfg.owner_accounts,
            now=bot.now(),
            request_id="qq:" + src.message_id if src.message_id else None,
        )
        _, result = await bot._call(bot.c.skills.run, dice, marker, arg, ctx)
        if result.note != "dice-replay":
            # 真实结果同时进入原有事件流，下一轮KP可以接着判定；不在这里自动推进剧情。
            await bot._call(
                bot.c.observe,
                body="qq",
                channel=src.channel,
                account=src.user_id,
                text=src.incoming.text,
                display_name=src.name,
                now=src.received_at or ctx.now,
                meta={"dice_command": True, "message_id": src.message_id},
            )
            await bot._call(
                bot.c.ingest.record_self,
                body="qq",
                channel=src.channel,
                content=result.text,
                ts=bot.now(),
                meta={"dice_result": True},
            )
        await bot._send(src, result.text, reply_to=src.message_id)

    async def handle_command(self, src: Source, line: str) -> None:
        from companion.bodies.qq.bot import HELP, NOTICE

        bot = self.bot
        cmd, _, arg = line.partition(" ")
        arg = arg.strip()
        is_owner = src.user_id in bot.cfg.owner_accounts
        pid = await bot._call(bot.c.people.ensure, "qq", src.user_id, src.name)

        if cmd == "记住":
            if not arg:
                await bot._send(src, "要我记住什么呢？比如：/记住 我周六要考试")
                return
            event: Event = await bot._call(
                bot.c.observe,
                body="qq",
                channel=src.channel,
                account=src.user_id,
                text=f"请记住：{arg}",
                display_name=src.name,
            )
            await bot._call(bot.c.remember, event, arg)
            await bot._send(src, "嗯，记下了，不会忘的。")
        elif cmd == "忘掉":
            if not arg:
                await bot._send(src, "要我忘掉什么呢？比如：/忘掉 生日")
                return
            offers = await bot._call(bot.c.forget_candidates, pid, arg)
            if not offers:
                await bot._send(src, f"我没找到和「{arg}」有关的、关于你的记忆。")
                return
            bot._forget_offers[pid] = (bot.now(), offers)
            lines = [f"{i}. {text[:60]}" for i, (_, _, text) in enumerate(offers, 1)]
            await bot._send(
                src,
                f"我找到这些和「{arg}」有关的记忆：\n"
                + "\n".join(lines)
                + "\n回复 /确认忘掉 编号（如 /确认忘掉 1 3）或 /确认忘掉 全部；不回复就算了。",
            )
        elif cmd == "确认忘掉":
            await self.confirm_forget(src, pid, arg)
        elif cmd == "记梗":
            await self.lexicon_add(src, arg)
        elif cmd == "忘梗":
            await self.lexicon_mute(src, arg, is_owner)
        elif cmd == "查梗":
            await self.lexicon_list(src, arg)
        elif cmd == "绑定":
            await self.request_bind(src, pid, arg, is_owner)
        elif cmd == "确认" and is_owner:
            await self.confirm_bind(src, arg)
        elif cmd == "说明":
            await bot._send(src, NOTICE.format(name=bot.c.name))
        elif cmd == "状态" and is_owner:
            statuses = await bot._call(bot.c.gateway.status)
            await bot._send(
                src,
                "\n".join(f"{'●' if s.available else '○'} {s.name}：{s.detail}" for s in statuses),
            )
        elif cmd in ("批准", "拒绝") and is_owner and src.message_type == "private":
            entry = bot._approvals.get(arg)
            if entry is None:
                await bot._send(src, "没有这个审批（可能已经超时了）。")
                return
            entry[1] = cmd == "批准"
            entry[0].set()
            await bot._send(src, "好，批准了。" if cmd == "批准" else "好，拒绝了。")
        elif cmd in {"任务", "任务状态", "继续任务", "停止任务", "追加任务", "压缩任务"}:
            ctx = bot._make_skill_ctx(src, pid, is_owner=is_owner)
            control = next((s for s in bot.c.skills.all if isinstance(s, TaskControl)), None)
            if control is None:
                await bot._send(src, "当前未加载后台任务控制器。")
                return
            try:
                if cmd == "追加任务" and "｜" not in arg and "|" not in arg:
                    task_number, _, addition = arg.partition(" ")
                    arg = task_number + "｜" + addition
                if cmd in {"任务", "继续任务"} and not bot.c.config.skills.enabled:
                    raise SkillError("技能总开关已关闭，不能启动或继续任务")
                call, result = await bot._call(
                    bot.c.skills.run, control, cmd, arg if cmd == "任务" else arg or "最近", ctx
                )
                if not result.ok:
                    await bot._send(src, result.text)
                else:
                    if call.later:
                        bot._spawn(bot._run_later(src, ctx, call))
                    await bot._send(src, result.text)
            except SkillError as e:
                await bot._send(src, str(e))
        elif cmd in ("帮助", "help"):
            await bot._send(src, HELP)
        # 其他以 / 开头的消息不理会，避免和别的机器人抢指令

    async def lexicon_add(self, src: Source, arg: str) -> None:
        bot = self.bot
        raw = arg.replace("|", "｜").strip()
        if "｜" in raw:
            parts = [p.strip() for p in raw.split("｜") if p.strip()]
        else:
            parts = raw.split(None, 1)
        if len(parts) < 2:
            await bot._send(src, "格式：/记梗 词条｜含义（末尾加 ｜全局 可设为全网通用）")
            return
        term, meaning = parts[0], parts[1]
        extra = parts[2] if len(parts) >= 3 else ""
        scope = (
            "global"
            if src.message_type == "private" or "全局" in extra
            else src.channel
        )
        policy = "light_echo" if "可接" in extra else "understand_only"
        entry = await bot._call(
            bot.c.lexicon.upsert_active,
            term=term,
            meaning=meaning,
            scope=scope,
            kind="net_meme" if scope == "global" else "group_slang",
            use_policy=policy,
            source="manual",
            pinned=True,
            now=bot.now(),
        )
        scope_label = "全网通用" if entry.scope == "global" else "本群专属"
        await bot._send(src, f"记住啦，「{entry.term}」（{scope_label}）：{entry.meaning}")

    async def lexicon_mute(self, src: Source, arg: str, is_owner: bool) -> None:
        bot = self.bot
        term = arg.strip()
        if not term:
            await bot._send(src, "要忘掉哪个词呢？比如：/忘梗 词条")
            return
        scope = None if is_owner else src.channel
        entry = await bot._call(bot.c.lexicon.mute, term, scope=scope)
        if entry is None:
            await bot._send(src, f"词典里没有找到「{term}」。")
            return
        await bot._send(src, f"好，以后不再提「{entry.term}」了。")

    async def lexicon_list(self, src: Source, arg: str) -> None:
        bot = self.bot
        keyword = arg.strip().casefold()
        entries = await bot._call(bot.c.lexicon.all, statuses=("active", "faded"))
        visible = [
            e
            for e in entries
            if (e.scope == "global" or e.scope == src.channel)
            and (
                not keyword
                or keyword in e.term.casefold()
                or keyword in e.meaning.casefold()
                or any(keyword in a.casefold() for a in e.aliases)
            )
        ]
        if not visible:
            empty_msg = (
                f"目前词典里还没有和「{arg.strip()}」相关的词条。"
                if keyword
                else "黑话词典还是空的。"
            )
            await bot._send(src, empty_msg)
            return
        lines = [
            f"- {e.term}（{'全网' if e.scope == 'global' else '本群'}）：{e.meaning}"
            for e in visible[:15]
        ]
        more = f"\n……共 {len(visible)} 条" if len(visible) > 15 else ""
        await bot._send(src, "我已经听懂的词条：\n" + "\n".join(lines) + more)

    async def confirm_forget(self, src: Source, pid: str, arg: str) -> None:
        from companion.bodies.qq.bot import FORGET_TTL

        bot = self.bot
        offer = bot._forget_offers.get(pid)
        if offer is None or bot.now() - offer[0] > FORGET_TTL:
            await bot._send(src, "没有待确认的忘记请求了，先发 /忘掉 关键词 吧。")
            return
        items = offer[1]
        if arg in ("全部", "all"):
            chosen = items
        else:
            nums = {int(n) for n in re.findall(r"\d+", arg)}
            chosen = [it for i, it in enumerate(items, 1) if i in nums]
        if not chosen:
            await bot._send(src, "没看懂要忘掉哪几条，用编号告诉我，比如 /确认忘掉 1 2。")
            return
        del bot._forget_offers[pid]
        n_mem, n_msg = await bot._call(bot.c.forget, [(k, m) for k, m, _ in chosen])
        extra = n_mem - len(chosen)
        note = f"（连同引用同一段对话的另外 {extra} 条记忆）" if extra > 0 else ""
        await bot._send(src, f"好，已经忘掉了{note}，相关的 {n_msg} 条聊天记录也删了。")

    async def request_bind(self, src: Source, pid: str, arg: str, is_owner: bool) -> None:
        from companion.bodies.qq.bot import BIND_PREFIX

        bot = self.bot
        parts = arg.split()
        if len(parts) != 2:
            await bot._send(src, "格式是 /绑定 平台 账号，比如 /绑定 minecraft Steve")
            return
        platform, account = parts[0].lower(), parts[1]
        if is_owner:
            await self.bind(src, platform, account, pid)
            return
        code = f"{bot.rng.randrange(10**4):04d}"
        safe_name = src.name.replace("\t", " ").replace("\r", " ").replace("\n", " ")
        await bot._call(
            bot.c.index.set_meta,
            BIND_PREFIX + code,
            f"{platform}\t{account}\t{pid}\t{safe_name}",
        )
        await bot._notify_owners(
            f"{src.name}（QQ {src.user_id}）想把 {platform}:{account} 绑定为 ta 本人。"
            f"同意的话回复 /确认 {code}"
        )
        await bot._send(src, "好，已经请主人确认了。")

    async def confirm_bind(self, src: Source, code: str) -> None:
        from companion.bodies.qq.bot import BIND_PREFIX

        bot = self.bot
        raw = await bot._call(bot.c.index.get_meta, BIND_PREFIX + code.strip())
        if not raw:
            await bot._send(src, "没有这个绑定请求。")
            return
        parts = raw.split("\t", 3)
        if len(parts) != 4:
            await bot._send(src, "绑定请求格式损坏，请重新发起 /绑定。")
            return
        platform, account, pid, name = parts
        await self.bind(src, platform, account, pid, who=name)
        await bot._call(bot.c.index.set_meta, BIND_PREFIX + code.strip(), "")

    async def bind(
        self, src: Source, platform: str, account: str, pid: str, who: str | None = None
    ) -> None:
        bot = self.bot
        try:
            await bot._call(bot.c.people.bind, platform, account, pid)
        except PeopleError as e:
            await bot._send(src, f"绑定失败：{e}")
            return
        await bot._send(src, f"好，{platform}:{account} 现在就是{who or '你'}了。")
