"""QQ 侧富媒体补全与收发辅助（看图/OCR/语音/合并转发/群文件收发，从 QQBot 拆分）。"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from companion import media
from companion.bodies.qq.message import (
    FORWARD_UNREAD,
    FileRef,
    ForwardRef,
    ImageRef,
    parse_segments,
    render_forward,
)
from companion.bodies.qq.onebot import OneBotError
from companion.media import MediaError
from companion.models.openai_compat import ModelError
from companion.skills import SkillContext, SkillError

if TYPE_CHECKING:
    from companion.bodies.qq.bot import QQBot, Source

log = logging.getLogger(__name__)


class QQMediaIO:
    """处理 QQ 消息的富媒体解析、引用展开、图片/文件下载与群文件查询。"""

    def __init__(self, bot: QQBot) -> None:
        self.bot = bot

    async def enrich(
        self, src: Source, addressed: bool, *, allow_active: bool = True
    ) -> tuple[str, list[str]]:
        bot = self.bot
        inc = src.incoming
        vision = bot.c.config.vision
        active = allow_active and bot._active(src.channel)
        read = vision.enabled and (addressed or active)
        max_images = 6 if (src.message_type == "private" or addressed) else 2
        descriptions: list[str] = []
        digests: list[str] = []
        looked = 0
        for ref in inc.images:
            label = "表情包" if ref.sticker else "图片"
            if not read or looked >= max_images:
                descriptions.append(await self.unseen(ref, label, "没看"))
                continue
            looked += 1
            desc, digest = await self.look(ref, src)
            descriptions.append(
                f"[{label}：{desc}]" if desc else await self.unseen(ref, label, "没看清")
            )
            if digest:
                digests.append(digest)
        forwards = [await self.read_forward(ref) for ref in inc.forwards]
        receive = addressed or active
        files = [await self.receive_file(ref, src, receive) for ref in inc.files]
        voice = await self.hear(src, receive) if inc.voice else None
        text = inc.fill(descriptions, forwards, files, voice)

        if inc.reply_to:
            text += await self.describe_quote(inc.reply_to, read and addressed, digests)
        return text, digests

    async def describe_quote(self, message_id: str, look: bool, digests: list[str]) -> str:
        bot = self.bot
        msg = await self.get_message(message_id)
        if msg is None:
            return "（引用了一条消息）"
        sender = msg.get("sender") or {}
        uid = str(sender.get("user_id", ""))
        who = (
            "你"
            if uid == bot.self_id
            else str(sender.get("card") or sender.get("nickname") or uid or "某人")
        )
        cached = bot._observed_quotes.get(message_id)
        if cached is not None:
            cached_text, cached_digests = cached
            digests.extend(d for d in cached_digests if d not in digests)
            body = cached_text.strip()
        else:
            quoted = parse_segments(msg.get("message"), bot.self_id)
            descriptions = []
            new_digests: list[str] = []
            for ref in quoted.images[:4]:
                label = "表情包" if ref.sticker else "图片"
                desc = None
                if look:
                    desc, digest = await self.look(ref, None)
                    if digest:
                        digests.append(digest)
                        new_digests.append(digest)
                descriptions.append(f"[{label}：{desc}]" if desc else f"[{label}（没看）]")
            for ref in quoted.images[4:]:
                label = "表情包" if ref.sticker else "图片"
                descriptions.append(f"[{label}（没看）]")
            body = quoted.fill(descriptions).strip()  # 引用的聊天记录只记作“[聊天记录]”
            if look and new_digests and "（没看" not in body:
                if len(bot._observed_quotes) >= 500:
                    bot._observed_quotes.pop(next(iter(bot._observed_quotes)))
                bot._observed_quotes[message_id] = (body, new_digests)
        if len(body) > 120:
            body = body[:119] + "…"
        said = "你说的" if who == "你" else f"{who}的话"
        return f"（引用了{said}：{body or '……'}）"

    async def read_forward(self, ref: ForwardRef) -> str:
        bot = self.bot
        nodes = ref.nodes
        if nodes is None and ref.id:
            try:
                data = await bot.client.call("get_forward_msg", {"id": ref.id})
            except (OneBotError, TimeoutError) as e:
                log.warning("取聊天记录失败：%s", e)
            else:  # NapCat 给 {"messages": [...]}，有的实现直接给列表
                nodes = data.get("messages") if isinstance(data, dict) else data
        if not isinstance(nodes, list) or not nodes:
            return FORWARD_UNREAD
        return render_forward(nodes, bot.self_id)

    async def unseen(self, ref: ImageRef, label: str, why: str) -> str:
        bot = self.bot
        if bot.cfg.ocr and not ref.sticker and (ref.url or ref.file):
            words = await self.ocr(ref)
            if words:
                return f"[{label}（{why}，图里的字：{words}）]"
        return f"[{label}（{why}）]"

    async def ocr(self, ref: ImageRef) -> str:
        from companion.bodies.qq.bot import OCR_MAX_CHARS

        bot = self.bot
        try:
            data = await bot.client.call("ocr_image", {"image": ref.url or ref.file}, timeout=30)
        except (OneBotError, TimeoutError) as e:
            log.info("识别图里的字失败：%s", e)
            return ""
        items = data.get("texts", []) if isinstance(data, dict) else data or []
        words = " ".join(str(t.get("text", "")).strip() for t in items if isinstance(t, dict))
        words = " ".join(words.split())
        return words if len(words) <= OCR_MAX_CHARS else words[: OCR_MAX_CHARS - 1] + "…"

    async def hear(self, src: Source, receive: bool) -> str:
        bot = self.bot
        if not (bot.cfg.voice_in and receive and src.message_id):
            return "[语音（没听）]"
        try:
            data = await bot.client.call(
                "fetch_ptt_text", {"message_id": int(src.message_id)}, timeout=30
            )
        except (OneBotError, TimeoutError, ValueError) as e:
            log.info("语音转文字失败：%s", e)
            return "[语音（没听清）]"
        text = str((data.get("text") if isinstance(data, dict) else data) or "").strip()
        return f"[语音：{text}]" if text else "[语音（没听清）]"

    async def receive_file(self, ref: FileRef, src: Source, receive: bool) -> str:
        bot = self.bot
        inbox = bot.inbox
        if not (inbox.cfg.enabled and receive):
            return inbox.skipped(ref.name, ref.size, "没收")
        if ref.size and ref.size > inbox.max_bytes:
            return inbox.skipped(ref.name, ref.size, f"超过 {inbox.cfg.max_mb:g} MB，没收")
        try:
            data = await self.download_file(ref, src)
            path = await asyncio.to_thread(inbox.save, ref.name, data, bot.now(), src.channel)
            reader = next((s for s in bot.c.skills.all if s.name == "read_files"), None)
            if reader is not None:
                ctx = SkillContext(
                    "qq",
                    src.channel,
                    "",
                    src.message_type == "private",
                    src.user_id in bot.cfg.owner_accounts,
                )
                try:
                    await asyncio.to_thread(reader.access.check_read, path.resolve(), ctx)
                except SkillError:
                    return inbox.skipped(ref.name, ref.size, "已关联为受保护资料，请用对应团务接口")
            text = await asyncio.to_thread(inbox.describe, path, ref.name)
        except (MediaError, OneBotError, OSError, TimeoutError) as e:
            log.warning("收文件失败（%s）：%s", ref.name, e)
            return inbox.skipped(ref.name, ref.size, "没收到")
        log.info("收到文件：%s", path)
        return text

    async def download_file(self, ref: FileRef, src: Source) -> bytes:
        bot = self.bot
        max_bytes = bot.inbox.max_bytes
        url = ref.url
        if not url and ref.file_id:
            try:
                data = await bot.client.call("get_file", {"file": ref.file_id}) or {}
            except (OneBotError, TimeoutError):
                data = {}
            local = data.get("file")
            if local and Path(local).is_file():
                if Path(local).stat().st_size > max_bytes:
                    raise MediaError("文件太大")
                return await asyncio.to_thread(Path(local).read_bytes)
            url = data.get("url")
            if not url and src.message_type == "group":
                params = {"group_id": int(src.group_id), "file_id": ref.file_id}
                if ref.busid is not None:
                    params["busid"] = ref.busid
                url = (await bot.client.call("get_group_file_url", params) or {}).get("url")
            elif not url and src.message_type == "private":
                url = (
                    await bot.client.call(
                        "get_private_file_url",
                        {"user_id": int(src.user_id), "file_id": ref.file_id},
                    )
                    or {}
                ).get("url")
        if not url:
            raise MediaError("拿不到文件地址")
        return await asyncio.to_thread(media.fetch, url, max_bytes=max_bytes)

    async def group_files(self, src: Source, query: str) -> list[dict]:
        bot = self.bot
        if src.message_type != "group" or src.group_id not in bot.cfg.groups:
            raise SkillError("只能查当前已接入QQ群的文件")
        if not query.strip() or len(query) > 120:
            raise SkillError("请用简短文件名关键词")
        words = query.casefold().split()
        queue, seen, matches = [None], set(), []
        deadline = asyncio.get_running_loop().time() + 25
        while queue and len(seen) < 16:
            folder = queue.pop(0)
            if folder in seen:
                continue
            seen.add(folder)
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            action = "get_group_files_by_folder" if folder else "get_group_root_files"
            params = {"group_id": int(src.group_id)}
            if folder:
                params["folder_id"] = folder
            data = await bot.client.call(action, params, timeout=min(remaining, 10)) or {}
            for item in data.get("files", []):
                name = str(item.get("file_name") or item.get("name") or "")
                if all(word in name.casefold() for word in words):
                    matches.append(item)
            queue.extend(
                str(item.get("folder_id"))
                for item in data.get("folders", [])
                if item.get("folder_id")
            )
        result = []
        for item in matches[:3]:
            name = str(item.get("file_name") or item.get("name") or "文件")
            ref = FileRef(
                name, str(item.get("file_id") or ""), item.get("file_size"), None, item.get("busid")
            )
            description = await self.receive_file(ref, src, True)
            result.append({"name": name, "result": description})
        if len(matches) > 3:
            result.append(
                {
                    "more": [str(i.get("file_name") or i.get("name")) for i in matches[3:20]],
                    "hint": "已取回前三份；更多文件请用更具体的关键词",
                }
            )
        if not result:
            result.append(
                {
                    "found": False,
                    "complete": not queue,
                    "hint": "当前已检查范围未匹配；可换更短的文件名关键词",
                }
            )
        return result

    async def look(self, ref: ImageRef, src: Source | None) -> tuple[str | None, str | None]:
        bot = self.bot
        try:
            data = await bot._download(ref)
            pid = None
            if ref.sticker and src is not None:
                pid = await bot._call(bot.c.people.ensure, "qq", src.user_id, src.name)
            return await bot._call(bot.c.look, data, sticker=ref.sticker, person_id=pid)
        except (MediaError, ModelError, OneBotError, OSError, TimeoutError) as e:
            log.warning("看图失败：%s", e)
            return None, None

    async def download(self, ref: ImageRef) -> bytes:
        bot = self.bot
        max_bytes = bot.c.config.vision.max_bytes
        url = ref.url
        if not url and ref.file:
            data = await bot.client.call("get_image", {"file": ref.file})
            local = (data or {}).get("file")
            if local and Path(local).is_file():
                p = Path(local)
                if p.stat().st_size > max_bytes:
                    raise MediaError(f"图片太大（超过 {max_bytes // 1024} KB）")
                return await asyncio.to_thread(p.read_bytes)
            url = (data or {}).get("url")
        if not url:
            raise MediaError("拿不到图片地址")
        return await asyncio.to_thread(media.fetch, url, max_bytes=max_bytes)

    async def message_images(self, message_id: str) -> list[bytes]:
        bot = self.bot
        msg = await self.get_message(message_id)
        if msg is None:
            return []
        out = []
        for ref in parse_segments(msg.get("message"), bot.self_id).images:
            try:
                out.append(await bot._download(ref))
            except (MediaError, OneBotError, OSError, TimeoutError) as e:
                log.info("取消息 %s 的图片失败：%s", message_id, e)
        return out

    async def get_message(self, message_id: str) -> dict[str, Any] | None:
        bot = self.bot
        try:
            msg = await bot.client.call("get_msg", {"message_id": int(message_id)})
        except (OneBotError, ValueError, TimeoutError) as e:
            log.warning("取被引用的消息失败：%s", e)
            return None
        return msg if isinstance(msg, dict) else None
