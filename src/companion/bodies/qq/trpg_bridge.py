"""QQ 侧跑团（TRPG）消息路由、追问识别与结果投递桥接层（从 QQBot 拆分）。"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import TYPE_CHECKING

from companion.skills import SkillContext, SkillError

if TYPE_CHECKING:
    from companion.bodies.qq.bot import QQBot, Source


class QQTrpgBridge:
    """隔离 QQ 消息流与 TRPG 主持/命令服务的路由与投递细节。"""

    def __init__(self, bot: QQBot) -> None:
        self.bot = bot

    async def route(self, src: Source) -> bool:
        bot = self.bot
        text = src.incoming.text.strip()
        direct_action = text.startswith(("/行动 ", "／行动 "))
        direct = text == "/团" or text.startswith(("/团 ", "／团 ", "/行动 ", "／行动 "))
        if (
            not direct
            and not bot._addressed(src)
            and re.search(r"\bgpt\b|\btoken\b|模型|后台|代码|程序|接口|额度", text, re.I)
        ):
            return False
        if not direct and (
            bot._not_for_me(src) or (bot._chatter(text) and not bot.c.trpg.host.is_control(text))
        ):
            return False
        if not direct and not bot.c.trpg.store.path.exists():
            return False
        if text.startswith(("团外：", "团外:", "OOC:", "ooc:")):
            src.incoming.text = text.split(":" if ":" in text[:5] else "：", 1)[1].strip()
            return False
        pid = await bot._call(bot.c.people.ensure, "qq", src.user_id, src.name)
        ctx = SkillContext(
            "qq",
            src.channel,
            pid,
            src.message_type == "private",
            src.user_id in bot.cfg.owner_accounts,
            now=bot.now(),
            trpg_mentioned=src.incoming.mentioned_self,
            request_id="qq:" + src.message_id if src.message_id else None,
        )
        campaign = await bot._trpg_call(bot.c.trpg.active, ctx)
        if not campaign:
            if direct_action:
                return True
            if not ctx.private and not ctx.trpg_mentioned:
                return direct
            if not direct and not bot.c.trpg.host.is_activation(text):
                return False
        # 已授权AI主持的自然语言控制也要在暂停时识别；不进入普通聊天模型猜权限。
        if not direct or direct_action:
            host_text = text.split(" ", 1)[1] if direct_action else text
            try:
                candidate = campaign or await bot._trpg_call(bot.c.trpg.service.campaign, ctx)
            except SkillError:
                candidate = None
            if (
                candidate
                and candidate["status"] == "active"
                and not bot._addressed(src)
                and not direct_action
                and not self.roleplay_input(text, candidate, ctx)
            ):
                return False
            if (
                not bot._addressed(src)
                and bot._chatter(text)
                and candidate
                and not candidate["state"].get("needs_confirmation")
                and not self.followup(text, candidate, ctx)
                and not await bot._trpg_call(bot.c.trpg.host.pending, candidate, ctx)
            ):
                return False
            host_route = bool(
                candidate
                and bot.c.trpg.host.enabled(candidate)
                and (
                    bot.c.trpg.host.is_control(host_text)
                    or (
                        candidate["status"] == "active"
                        and bot.c.config.trpg.auto_route
                        and candidate["state"]["members"].get(pid, {}).get("character")
                    )
                )
            )
            if host_route:
                bot._trpg_questions.pop((ctx.channel, ctx.person_id), None)
                busy_key = candidate["id"]
                quick = bot.c.trpg.host.is_quick_control(host_text)
                if busy_key in bot._trpg_busy and not quick:
                    # 推理中的闲聊留在普通记忆，不积压成下一轮玩家行动。
                    await bot._call(
                        bot.c.observe,
                        body="qq",
                        channel=src.channel,
                        account=src.user_id,
                        text=text,
                        display_name=src.name,
                        now=src.received_at or bot.now(),
                        meta={"message_id": src.message_id, "trpg_waiting": True, "fiction": True},
                    )
                    if (
                        not bot._trpg_busy[busy_key]
                        and bot._can_send()
                        and (src.incoming.mentioned_self or src.message_type == "private")
                    ):
                        bot._trpg_busy[busy_key] = True
                        bot._sent_times.append(bot.now())
                        await bot._send(
                            src,
                            "正在判断上一条行动，请稍候；这条没有排队执行。"
                            "“查看状态”和“暂停跑团”仍可用。",
                            reply_to=src.message_id,
                        )
                    return True
                # 程序控制不受普通聊天发言额度阻挡，尤其不能吞掉暂停。
                if not quick and not bot._can_send():
                    return True
                if not quick:
                    bot._sent_times.append(bot.now())
                    bot._trpg_busy[busy_key] = False
                try:
                    result = await bot._trpg_call(bot.c.trpg.host.handle, ctx, host_text)
                    return await self.deliver(src, ctx, result)
                except (SkillError, ValueError) as error:
                    return await self.deliver(
                        src, ctx, bot.c.trpg.host.notice(candidate["id"], str(error))
                    )
                finally:
                    if not quick:
                        bot._trpg_busy.pop(busy_key, None)
        role = bot.c.trpg.service.role(campaign, ctx) if campaign else "observer"
        if not direct:
            if not campaign or not bot.c.config.trpg.auto_route:
                return False
            if role == "observer":
                addressed = (
                    src.message_type == "private"
                    or src.incoming.mentioned_self
                    or any(name in text for name in bot.cfg.aliases)
                    or (src.incoming.reply_to and src.incoming.reply_to in bot._sent_ids)
                )
                if addressed:
                    return False
                await bot._call(
                    bot.c.observe,
                    body="qq",
                    channel=src.channel,
                    account=src.user_id,
                    text=text,
                    display_name=src.name,
                    now=src.received_at or bot.now(),
                    meta={"message_id": src.message_id, "trpg_observer": True},
                )
                return True  # 保留日常记忆，跑团时不为旁观闲聊额外触发模型。
            if not campaign["state"]["members"][pid].get("character"):
                return False  # 无角色的KP仍可按普通方式谈论团务。
        if not bot._can_send():
            return True
        bot._sent_times.append(bot.now())
        try:
            if text.startswith(("/行动 ", "／行动 ")) or not direct:
                description = text.split(" ", 1)[1] if direct else text
                result = await bot._trpg_call(bot.c.trpg.act, ctx, description)
            else:
                line = text.split(" ", 1)[1] if " " in text else "帮助"
                result = await bot._trpg_call(
                    bot.c.trpg.command,
                    ctx,
                    line,
                    resolve_person=lambda who: bot.c.people.ensure("qq", who),
                )
            return await self.deliver(src, ctx, result)
        except (SkillError, ValueError) as error:
            if campaign:
                return await self.deliver(
                    src, ctx, bot.c.trpg.host.notice(campaign["id"], str(error))
                )
            await bot._send(
                src,
                "我还没找到这里的团。先由管理员建立或恢复存档后，我再接着主持。",
                reply_to=src.message_id,
            )
            return True

    def roleplay_input(self, text: str, campaign: dict, ctx: SkillContext) -> bool:
        bot = self.bot
        if bot.c.trpg.host.is_control(text):
            return True
        if self.followup(text, campaign, ctx):
            return True
        word = text.strip().strip("，,.。!！?？")
        member = campaign["state"]["members"].get(ctx.person_id, {})
        card = campaign["state"]["characters"].get(member.get("character"), {})
        if word in card.get("skills", {}) or word in card.get("items", {}):
            return True
        scene = campaign["state"]["scenes"].get(campaign["state"]["scene"], {})
        if any(
            word.startswith(alias)
            for action in scene.get("actions", [])
            for alias in action.get("aliases", [])
            if alias
        ):
            return True
        return bool(
            re.search(
                r"^(?:(?:我|她|他)(?:想|要|准备|打算|先|再|重新|接着|仔细|认真|慢慢|试着|尝试){0,3}"
                r"(?:使用|用|对|向|把|拿|走|去|回|进|出|查看|看看|检查|观察|搜|翻|听|聆听|说|问|攻击|移动|跑|爬|等|蹲|趴|坐|站|躺)"
                r"|对|向|使用|用|拿|走|去|回|进|出|查看|看看|检查|观察|搜|翻|打开|关上|攻击|砍|挥|开枪|射击|闪避|反击|躲|投|掷"
                r"|换.*方式观察|从.+(?:拿出|取出))",
                word,
            )
        )

    def followup(self, text: str, campaign: dict, ctx: SkillContext) -> bool:
        bot = self.bot
        question = bot._trpg_questions.get((ctx.channel, ctx.person_id))
        if not question or campaign["status"] != "active":
            return False
        stamp, cid, version, asked = question
        if (
            cid != campaign["id"]
            or version != campaign["version"]
            or bot.now() - stamp > timedelta(seconds=180)
        ):
            return False
        word = text.strip().strip("，,.。!！?？")
        if word in {"好", "好的", "可以", "嗯", "对", "是", "是的", "那就这样", "就这个", "就它"}:
            return bool(re.search(r"吗|是否|要不要|能不能|愿不愿|行不行|好不好|可不可以", asked))
        scene = campaign["state"]["scenes"].get(campaign["state"]["scene"], {})
        member = campaign["state"]["members"].get(ctx.person_id, {})
        card = campaign["state"]["characters"].get(member.get("character"), {})
        if 2 <= len(word) <= 20 and (
            word in asked or word in scene.get("public", "") or word in card.get("items", {})
        ):
            return True
        return bool(
            re.search(
                r"(?:失败|风险|成功率|难度|检定|投骰|掷骰|奖励|惩罚|SAN|幸运).*[吗么？?]|"
                r"^(?:为什么|怎么).*(?:失败|风险|检定|投骰)",
                text,
            )
        )

    async def deliver(self, src: Source, ctx: SkillContext, result: dict) -> bool:
        bot = self.bot
        if result.get("campaign") and result.get("visibility") != "kp" and not result.get("spoken"):
            try:
                camp = await bot._trpg_call(bot.c.trpg.service.campaign, ctx, result["campaign"])
            except SkillError:
                camp = None
            if camp is not None and bot.c.trpg.host.enabled(camp):
                result = await bot._trpg_call(
                    bot.c.trpg.host.present, ctx, result, src.incoming.text
                )
                await bot._trpg_call(bot.c.trpg.host._outbox, result)
        allowed, saved_text = await bot._trpg_call(
            bot.c.trpg.prepare_delivery, result.get("outbox")
        )
        if not allowed:
            return True  # 已发/发送状态未知；查询战报即可，不盲目重发。
        output = saved_text or result["text"]
        # 群里只回已批准的程序摘要；完整KP原文的查询本身也要求私聊。
        if result.get("visibility") == "kp" and not ctx.private:
            output = "KP操作已保存，未公开准备材料；详细内容请私聊或到控制台查看。"
        sent = await bot._send_reply(src, output, reply_to=src.message_id)
        await bot._trpg_call(bot.c.trpg.delivery, result.get("outbox"), sent)
        question_key = (ctx.channel, ctx.person_id)
        bot._trpg_questions.pop(question_key, None)
        if sent and result.get("campaign") and result.get("visibility") != "kp":
            current = await bot._trpg_call(bot.c.trpg.service.campaign, ctx, result["campaign"])
            questions = re.findall(r"[^。！？.!?\n]{1,400}[？?]", output)
            if current["status"] == "active" and questions:
                asked = questions[-1]
                if not re.search(r"(?:做什么|怎么做|什么打算|准备做什么)", asked):
                    bot._trpg_questions[question_key] = (
                        bot.now(),
                        current["id"],
                        current["version"],
                        asked,
                    )
        for path in result.get("files", []):
            if sent:
                await bot._send_file(src, path)
        if sent and result.get("visibility") == "public":
            await bot._call(
                bot.c.ingest.record_self,
                body="qq",
                channel=src.channel,
                content="跑团公开记录（虚构）：" + output[:2400],
                ts=bot.now(),
                meta={"fiction": True, "campaign": result.get("campaign"), "trpg_public": True},
            )
        return True
