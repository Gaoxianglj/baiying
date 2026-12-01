"""黑话与梗的自主学习管线：实时查梗沉淀 + 后台潜水发现与 DeepSeek Search 核验。

两条学习通道：
1. 实时通道（learn_from_live_search）：白璎在对话中为了听懂梗悄悄调用【搜索】后，
   自动提炼词条写入词典，下次直接听懂，不再重复搜索。
2. 离线通道（observe_session + resolve_candidates + backfill_groups）：
   - 潜水发现：从群聊会话里提取白璎可能不懂的网络热梗、ACGN/游戏术语、群内专属黑话；
   - 观察期过滤：普通候选至少在群里出现 min_seen_to_learn 次才转入核验（有人直接解释则立刻核验）；
   - 自动分流：全网梗/术语走 DeepSeek Search API 查证后入 global，
     查不到或明显的群内自造黑话结合多条群聊例句归纳后入 group:<gid>。
"""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from companion.config import LexiconConfig
from companion.memory.events import Event
from companion.memory.lexicon import (
    LexiconBook,
    LexiconEntry,
    LexiconKind,
    UsePolicy,
    normalize_term,
)
from companion.memory.people import SELF_ID, PeopleRegistry
from companion.models.gateway import ModelGateway
from companion.models.openai_compat import ChatMessage, ModelError
from companion.skills.base import SkillError

log = logging.getLogger(__name__)

# 判断一次实时搜索是否是在查梗/黑话（命中查询词或搜索结果特征即触发轻量沉淀）
_SLANG_QUERY_RE = re.compile(
    r"什么梗|啥梗|黑话|什么意思|啥意思|网络用语|网络热词|流行语|缩写|含义|出处|烂梗|梗百科|meme|slang",
    re.IGNORECASE,
)
_SLANG_RESULT_RE = re.compile(
    r"什么梗|网络流行语|网络用语|网络热词|流行梗|黑话|缩写|谐音梗|饭圈|二次元|贴吧|B站|哔哩哔哩|抖音|热梗|出圈|玩梗",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"https?://\S+")
_SKIP_CONTENT_RE = re.compile(r"^\[(?:图片|表情包|语音|文件|聊天记录)（没看[^）]*）\]$")


OBSERVE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "terms": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "term": {"type": "string"},
                    "aliases": {"type": "array", "items": {"type": "string"}},
                    "kind": {"type": "string", "enum": ["net_meme", "group_slang", "fandom_term"]},
                    "inferred_meaning": {"type": "string"},
                    "usage_hint": {"type": "string"},
                    "use_policy": {"type": "string", "enum": ["understand_only", "light_echo"]},
                    "needs_search": {"type": "boolean"},
                    "explicit_explanation": {"type": "boolean"},
                    "sources": {"type": "array", "items": {"type": "string"}},
                },
                "required": [
                    "term",
                    "aliases",
                    "kind",
                    "inferred_meaning",
                    "usage_hint",
                    "use_policy",
                    "needs_search",
                    "explicit_explanation",
                    "sources",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["terms"],
    "additionalProperties": False,
}

OBSERVE_PROMPT = """你在帮温柔安静的文学少女 AI「{name}」整理群聊里出现的「黑话、网络梗、圈层术语与群内私梗」。请输出 json。

目标：挑出群聊中真正带有“梗、黑话、特定缩写、谐音、二次元/游戏圈黑话、或群内专属戏称/典故”的词条，帮助她“听得懂大家在说什么”。

严格筛选标准（宁缺毋滥）：
- 不要收录普通日常词汇、常见成语、普通人名/地名、技术名词（如 Python、API、显卡）、普通语气词（哈哈、确实、草、笑死、牛逼、卧槽）。
- 不要收录已经列在【已知词典】里的词条（除非你发现它在这里有全新的群内变体/别名，或者出现了非常典型的群聊例句需要补录）。
- 重点关注：
  1. net_meme：网络热梗、流行语、缩写、谐音梗（如 yygq、哈基米、牢大、尊嘟假嘟、典、绷不住 等）；
  2. fandom_term：游戏/动画/漫画/跑团/二次元等圈层黑话与简称（如 吃井、歪了、大保底、发癫、刀子 等）；
  3. group_slang：这个群特有的内部梗、群友专属戏称、某次名场面的代称（网上查不到的）。
- term：2～12 字的简洁词条（常见英文/数字缩写或极典型单字梗如“典”“绷”也可以）。
- inferred_meaning：只根据这段聊天能直接看出的意思写一句简短解释；看不出就留空字符串 ""，绝不要瞎猜。
- needs_search：全网梗或圈层术语、或仅凭上下文看不确切的填 true；明显是群内专属私梗且网上不可能查到的填 false。
- explicit_explanation：如果对话里有人明确解释了这个词的意思，或者有人专门拿这个词考/问 {name}，填 true；否则填 false。
- use_policy：
  - "understand_only"：低俗、粗口、攻击性、擦边、过于抽象或不符合温柔文静形象的梗（她只需要听懂，绝不主动说）；
  - "light_echo"：轻松无害、带点可爱或幽默感，气氛合适时可以轻巧接半句的梗。
- usage_hint：一句话说明大家怎么用这个词、{name} 听懂即可还是可轻巧附和。
- sources：必须填写依据的消息编号（如 ["E3", "E8"]），不能编造；没有合适词条时返回 {{"terms": []}}。
- 严格区分 kind：全网流行梗填 "net_meme"，游戏/动漫/跑团圈层黑话填 "fandom_term"，本群特有的群友戏称/内部典故填 "group_slang"（不要把群友绰号标成 net_meme）。

json 格式示例：
{{"terms": [{{"term": "哈基米", "aliases": ["hajimi"], "kind": "net_meme", "inferred_meaning": "", "usage_hint": "听懂即可，气氛合适可轻巧接半句", "use_policy": "light_echo", "needs_search": true, "explicit_explanation": false, "sources": ["E3"]}}]}}"""


RESOLVE_SEARCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "understood": {"type": "boolean"},
        "scope": {"type": "string", "enum": ["global", "group"]},
        "kind": {"type": "string", "enum": ["net_meme", "group_slang", "fandom_term"]},
        "term": {"type": "string"},
        "aliases": {"type": "array", "items": {"type": "string"}},
        "meaning": {"type": "string"},
        "usage_hint": {"type": "string"},
        "use_policy": {"type": "string", "enum": ["understand_only", "light_echo"]},
    },
    "required": [
        "understood",
        "scope",
        "kind",
        "term",
        "aliases",
        "meaning",
        "usage_hint",
        "use_policy",
    ],
    "additionalProperties": False,
}

RESOLVE_SEARCH_PROMPT = """你在帮温柔安静的文学少女 AI「{name}」核实并整理一条网络梗/黑话词条。请输出 json。

根据提供的【词条】【群聊例句】和【联网搜索结果】判断：
1. understood：是否真的明确了它的意思。如果搜索结果完全不相关、且群聊例句也看不懂，设 false。
2. scope：全网通用的热梗/游戏动漫术语填 "global"；只有这个群才这样用、网上查不到但群聊例句已经能确定意思的填 "group"。
3. meaning：一句直白、准确的中文释义（80 字以内），讲清楚“指什么、什么语气/出处”，不要写成长篇百科。
4. usage_hint：一句话说明语境与分寸（默认以听懂为主；只有轻松无害的才写“气氛合适可轻巧接半句”）。
5. use_policy：
   - 粗俗、低俗、脏话、攻击性、地狱笑话、擦边或过分抽象的烂梗一律填 "understand_only"；
   - 轻松无害、和文静少女调性不冲突的填 "light_echo"。
6. aliases：常见缩写、谐音、英文/拼音变体（最多 5 个，没有填 []）。
7. 注意对照【群聊例句】：如果某个词在群里还有额外谐音/圈层用法（例如把某AI模型谐音叫成某个梗），请在 meaning 里一并点出。
严格只依据给定材料总结，不要输出 HTML 转义字符（如 &ldquo;），不编造搜索结果和例句里没有的内容。

json 格式示例：
{{"understood": true, "scope": "global", "kind": "net_meme", "term": "尊嘟假嘟", "aliases": [], "meaning": "...", "usage_hint": "...", "use_policy": "light_echo"}}"""


RESOLVE_GROUP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "understood": {"type": "boolean"},
        "meaning": {"type": "string"},
        "usage_hint": {"type": "string"},
        "use_policy": {"type": "string", "enum": ["understand_only", "light_echo"]},
        "aliases": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["understood", "meaning", "usage_hint", "use_policy", "aliases"],
    "additionalProperties": False,
}

RESOLVE_GROUP_PROMPT = """你在帮「{name}」归纳一条【群内专属黑话/内部梗】。请输出 json。

根据【词条】【已有推断】和【多条群聊例句】：
- 如果从例句里能清晰看出这个词在群里的稳定含义，understood 设 true，用一句话写出准确释义（80 字以内）与用法提示；
- 如果例句太少或语境太模糊、无法确定意思，understood 设 false，不要硬猜。
- use_policy：涉及调侃他人痛处、粗俗或过界的一律设 "understand_only"；轻松友善的设 "light_echo"。

json 格式示例：
{{"understood": true, "meaning": "...", "usage_hint": "...", "use_policy": "light_echo", "aliases": []}}"""


LIVE_LEARN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "is_slang": {"type": "boolean"},
        "term": {"type": "string"},
        "aliases": {"type": "array", "items": {"type": "string"}},
        "kind": {"type": "string", "enum": ["net_meme", "group_slang", "fandom_term"]},
        "meaning": {"type": "string"},
        "usage_hint": {"type": "string"},
        "use_policy": {"type": "string", "enum": ["understand_only", "light_echo"]},
    },
    "required": [
        "is_slang",
        "term",
        "aliases",
        "kind",
        "meaning",
        "usage_hint",
        "use_policy",
    ],
    "additionalProperties": False,
}

LIVE_LEARN_PROMPT = """你在帮「{name}」把刚刚联网查清楚的一个网络梗/黑话/术语记进词典。请输出 json。

根据【对方说的话】【搜索关键词】和【搜索结果】：
- 如果这次查的确实是网络热梗、流行语、黑话、缩写或圈层术语，且搜索结果已经说清含义：is_slang 设 true，提炼规范的词条名 term（去掉“什么梗”“是什么意思”等后缀）、一句话释义 meaning（80 字以内）、简短用法 usage_hint、合适别名 aliases 与 use_policy。
- 如果只是查天气、新闻、百科知识、普通资料、或根本没查明白：is_slang 设 false。
- use_policy：低俗、粗口、攻击性、擦边、地狱笑话一律 "understand_only"；轻松无害可填 "light_echo"。

json 格式示例：
{{"is_slang": true, "term": "尊嘟假嘟", "aliases": [], "kind": "net_meme", "meaning": "...", "usage_hint": "...", "use_policy": "light_echo"}}"""


@dataclass
class LexiconLearnReport:
    observed_new: int = 0
    observed_updated: int = 0
    searched: int = 0
    activated: list[str] = field(default_factory=list)
    search_failed: list[str] = field(default_factory=list)
    batches: int = 0
    errors: list[str] = field(default_factory=list)


SearchFn = Callable[[str], tuple[str, list[str]]]


def looks_like_slang_search(query: str, result_text: str) -> bool:
    """判断一次实时联网搜索是否可能是在查网络梗/黑话。"""
    if not result_text.strip() or "没有找到结果" in result_text:
        return False
    return bool(_SLANG_QUERY_RE.search(query) or _SLANG_RESULT_RE.search(result_text))


class LexiconLearner:
    """黑话与梗的候选提取、联网查证与沉淀器。"""

    def __init__(
        self,
        *,
        persona_name: str,
        gateway: ModelGateway,
        book: LexiconBook,
        people: PeopleRegistry,
        config: LexiconConfig,
        search_fn: SearchFn | None = None,
    ) -> None:
        self.name = persona_name
        self.gateway = gateway
        self.book = book
        self.people = people
        self.cfg = config
        self.search_fn = search_fn

    # ---- 通道 1：实时静默查梗后自动入词典 ----

    def learn_from_live_search(
        self,
        *,
        user_query: str,
        search_query: str,
        search_result: str,
        channel: str,
        event_ids: list[str] | None = None,
        now: datetime | None = None,
    ) -> LexiconEntry | None:
        if not self.cfg.enabled or not looks_like_slang_search(search_query, search_result):
            return None
        now = now or datetime.now(UTC)
        prompt = (
            f"【对方说的话】\n{user_query[:400]}\n\n"
            f"【搜索关键词】\n{search_query[:128]}\n\n"
            f"【搜索结果】\n{search_result[:2500]}"
        )
        data, _ = self.gateway.chat_json(
            [
                ChatMessage("system", LIVE_LEARN_PROMPT.format(name=self.name)),
                ChatMessage("user", prompt),
            ],
            LIVE_LEARN_SCHEMA,
            purpose="lexicon",
        )
        if not data.get("is_slang"):
            return None
        term = _clean_text(data.get("term"))
        meaning = _clean_text(data.get("meaning"))
        if not term or not meaning:
            return None
        kind: LexiconKind = _valid_kind(data.get("kind"))
        scope = channel if kind == "group_slang" and channel.startswith("group:") else "global"
        urls = list(dict.fromkeys(_URL_RE.findall(search_result)))[:2]
        entry = self.book.upsert_active(
            term=term,
            meaning=meaning,
            scope=scope,
            kind=kind,
            aliases=[_clean_text(a) for a in data.get("aliases") or []],
            usage_hint=_clean_text(data.get("usage_hint")),
            use_policy=_valid_policy(data.get("use_policy")),
            source="live_search",
            search_urls=urls,
            examples=[user_query[:140]] if user_query.strip() else [],
            event_ids=event_ids or [],
            now=now,
        )
        log.info("实时查梗已记入词典：%s（%s）→ %s", entry.term, entry.scope, entry.meaning[:40])
        return entry

    # ---- 通道 2：离线潜水观察 ----

    def observe_session(
        self,
        events: list[Event],
        *,
        now: datetime | None = None,
        allow_private: bool = False,
    ) -> LexiconLearnReport:
        report = LexiconLearnReport()
        if not self.cfg.enabled or not events:
            return report
        channel = events[0].channel
        if self.cfg.learn_in_groups_only and not allow_private and not channel.startswith("group:"):
            return report
        cleaned = [e for e in events if _useful_for_lexicon(e)]
        if len(cleaned) < 2:
            return report
        now = now or datetime.now(UTC)

        refs = {f"E{i}": e for i, e in enumerate(cleaned, 1)}
        transcript = "\n".join(
            f"[{ref}] {self._speaker(e)}：{e.content[:240]}" for ref, e in refs.items()
        )
        known_terms = [
            e.term
            for e in self.book.all(statuses=("active", "faded", "muted"))
            if e.scope in ("global", channel)
        ][:120]
        user_msg = (
            "【已知词典（尽量不要重复提取）】\n"
            + ("、".join(known_terms) if known_terms else "（暂无）")
            + "\n\n【群聊对话】\n"
            + transcript
        )
        data, _ = self.gateway.chat_json(
            [
                ChatMessage("system", OBSERVE_PROMPT.format(name=self.name)),
                ChatMessage("user", user_msg),
            ],
            OBSERVE_SCHEMA,
            purpose="lexicon",
        )
        report.batches = 1
        seen_in_batch: set[str] = set()
        for raw in data.get("terms") or []:
            if not isinstance(raw, dict):
                continue
            term = " ".join(str(raw.get("term") or "").strip().split())
            if not term or len(term) > 24:
                continue
            key = normalize_term(term)
            if key in seen_in_batch:
                continue
            src_refs = [s for s in (raw.get("sources") or []) if s in refs]
            if not src_refs:
                continue
            seen_in_batch.add(key)
            src_events = [refs[s] for s in src_refs]
            kind = _valid_kind(raw.get("kind"))
            needs_search = bool(raw.get("needs_search", kind != "group_slang"))
            if not needs_search and kind == "net_meme":
                # 无需联网查的通常是本群专属黑话，避免错误标成 global
                kind = "group_slang"
            scope = channel if kind == "group_slang" else "global"
            examples = [f"{self._speaker(e)}：{e.content[:110]}" for e in src_events[:2]]
            entry, created = self.book.record_observation(
                term=term,
                scope=scope,
                kind=kind,
                aliases=[_clean_text(a) for a in raw.get("aliases") or []],
                inferred_meaning=_clean_text(raw.get("inferred_meaning")),
                usage_hint=_clean_text(raw.get("usage_hint")),
                use_policy=_valid_policy(raw.get("use_policy")),
                needs_search=needs_search,
                explicit_explanation=bool(raw.get("explicit_explanation", False)),
                examples=examples,
                event_ids=[e.id for e in src_events],
                hits=len(src_events),
                now=now,
            )
            if created:
                report.observed_new += 1
            else:
                report.observed_updated += 1
        return report

    # ---- 通道 2：候选项核验（DeepSeek Search / 群聊上下文归纳） ----

    def resolve_candidates(
        self,
        *,
        now: datetime | None = None,
        max_searches: int | None = None,
        min_seen: int | None = None,
        bypass_daily_quota: bool = False,
    ) -> LexiconLearnReport:
        report = LexiconLearnReport()
        if not self.cfg.enabled:
            return report
        now = now or datetime.now(UTC)
        threshold = self.cfg.min_seen_to_learn if min_seen is None else min_seen
        candidates = self.book.pending_candidates(
            min_seen=threshold,
            retry_failed_days=self.cfg.retry_failed_days,
            now=now,
        )
        search_cap = (
            self.cfg.daily_search_limit if max_searches is None else max(0, max_searches)
        )
        searches_used = 0

        for entry in candidates:
            try:
                if entry.needs_search:
                    if self.search_fn is None:
                        # 没配搜索但群聊上下文已足够明确时，仍可尝试按群聊归纳
                        if entry.meaning and (entry.explicit_explanation or len(entry.examples) >= 2):
                            self._resolve_from_group_context(entry, now, report)
                        continue
                    if searches_used >= search_cap:
                        continue
                    if not bypass_daily_quota and not self.book.can_search_today(
                        self.cfg.daily_search_limit, now
                    ):
                        continue
                    self._resolve_with_search(entry, now, report, count_quota=not bypass_daily_quota)
                    searches_used += 1
                else:
                    self._resolve_from_group_context(entry, now, report)
            except (ModelError, SkillError) as e:
                log.warning("核验黑话词条「%s」失败：%s", entry.term, e)
                report.errors.append(f"{entry.term}：{e}")
        return report

    def _resolve_with_search(
        self,
        entry: LexiconEntry,
        now: datetime,
        report: LexiconLearnReport,
        *,
        count_quota: bool = True,
    ) -> None:
        assert self.search_fn is not None
        query = (
            f"{entry.term} 是什么意思"
            if entry.kind == "fandom_term"
            else f"{entry.term} 什么梗 网络用语"
        )
        text, urls = self.search_fn(query)
        report.searched += 1
        if count_quota:
            self.book.record_search_quota(now)
        user_msg = (
            f"【词条】{entry.term}\n"
            f"【已有别名】{'、'.join(entry.aliases) or '（无）'}\n"
            f"【初步推断】{entry.meaning or '（无）'}\n"
            f"【群聊例句】\n"
            + ("\n".join(f"- {x}" for x in entry.examples) or "（无）")
            + "\n\n【联网搜索结果】\n"
            + (text[:2500] if text else "（未搜到相关网页结果）")
        )
        data, _ = self.gateway.chat_json(
            [
                ChatMessage("system", RESOLVE_SEARCH_PROMPT.format(name=self.name)),
                ChatMessage("user", user_msg),
            ],
            RESOLVE_SEARCH_SCHEMA,
            purpose="lexicon",
        )
        if not data.get("understood") or not str(data.get("meaning") or "").strip():
            self.book.mark_search_attempt(entry.id, failed=True, now=now)
            report.search_failed.append(entry.term)
            return
        scope = (
            "global"
            if data.get("scope") == "global" or not entry.scope.startswith("group:")
            else entry.scope
        )
        term = _clean_text(data.get("term")) or entry.term
        updated = self.book.upsert_active(
            term=term,
            meaning=_clean_text(data["meaning"]),
            scope=scope,
            kind=_valid_kind(data.get("kind") or entry.kind),
            aliases=[*entry.aliases, *(_clean_text(a) for a in data.get("aliases") or [])],
            usage_hint=_clean_text(data.get("usage_hint")) or entry.usage_hint,
            use_policy=_valid_policy(data.get("use_policy") or entry.use_policy),
            source="web_search" if text else "group_context",
            search_urls=urls,
            examples=entry.examples,
            event_ids=entry.event_ids,
            now=now,
        )
        # 如果合并改名成了别的主词条且旧 candidate 残留，清掉旧 candidate
        if updated.id != entry.id and self.book.get(entry.id) is not None:
            self.book.remove(entry.id)
        report.activated.append(updated.term)

    def _resolve_from_group_context(
        self, entry: LexiconEntry, now: datetime, report: LexiconLearnReport
    ) -> None:
        if not entry.examples and not entry.meaning:
            return
        user_msg = (
            f"【词条】{entry.term}\n"
            f"【已有别名】{'、'.join(entry.aliases) or '（无）'}\n"
            f"【已有推断】{entry.meaning or '（无）'}\n"
            f"【群聊例句】\n"
            + ("\n".join(f"- {x}" for x in entry.examples) or "（无）")
        )
        data, _ = self.gateway.chat_json(
            [
                ChatMessage("system", RESOLVE_GROUP_PROMPT.format(name=self.name)),
                ChatMessage("user", user_msg),
            ],
            RESOLVE_GROUP_SCHEMA,
            purpose="lexicon",
        )
        if not data.get("understood") or not str(data.get("meaning") or "").strip():
            self.book.mark_search_attempt(entry.id, failed=True, now=now)
            report.search_failed.append(entry.term)
            return
        scope = entry.scope if entry.scope.startswith("group:") else "global"
        updated = self.book.upsert_active(
            term=entry.term,
            meaning=_clean_text(data["meaning"]),
            scope=scope,
            kind="group_slang",
            aliases=[*entry.aliases, *(_clean_text(a) for a in data.get("aliases") or [])],
            usage_hint=_clean_text(data.get("usage_hint")) or entry.usage_hint,
            use_policy=_valid_policy(data.get("use_policy") or entry.use_policy),
            source="group_context",
            examples=entry.examples,
            event_ids=entry.event_ids,
            now=now,
        )
        report.activated.append(updated.term)

    # ---- 历史群聊一次性回溯总结 ----

    def backfill_groups(
        self,
        events: list[Event],
        *,
        channel: str | None = None,
        now: datetime | None = None,
        batch_messages: int = 100,
        batch_chars: int = 8000,
        max_searches: int = 30,
        min_seen: int = 1,
        progress: Callable[[str], None] | None = None,
    ) -> LexiconLearnReport:
        """把历史群聊消息分批总结进黑话词典，并用 DeepSeek Search 查明全网梗。"""
        now = now or datetime.now(UTC)
        total = LexiconLearnReport()
        by_channel: dict[str, list[Event]] = {}
        for e in events:
            if not e.channel.startswith("group:"):
                continue
            if channel is not None and e.channel != channel:
                continue
            if _useful_for_lexicon(e):
                by_channel.setdefault(e.channel, []).append(e)

        for ch, ch_events in sorted(by_channel.items()):
            ch_events.sort(key=lambda e: e.ts)
            batches = _chunk_events(ch_events, max_messages=batch_messages, max_chars=batch_chars)
            if progress:
                progress(f"{ch}：有效消息 {len(ch_events)} 条，分 {len(batches)} 批扫描")
            for idx, batch in enumerate(batches, 1):
                try:
                    part = self.observe_session(batch, now=now)
                    total.observed_new += part.observed_new
                    total.observed_updated += part.observed_updated
                    total.batches += part.batches
                    if progress:
                        progress(
                            f"  [{ch}] 第 {idx}/{len(batches)} 批：新增候选 {part.observed_new}，更新 {part.observed_updated}"
                        )
                except ModelError as e:
                    msg = f"{ch} 第 {idx} 批扫描失败：{e}"
                    log.warning(msg)
                    total.errors.append(msg)

        if progress:
            progress(f"开始核验候选项（最多联网搜索 {max_searches} 次）…")
        resolved = self.resolve_candidates(
            now=now,
            max_searches=max_searches,
            min_seen=min_seen,
            bypass_daily_quota=True,
        )
        total.searched += resolved.searched
        total.activated.extend(resolved.activated)
        total.search_failed.extend(resolved.search_failed)
        total.errors.extend(resolved.errors)
        return total

    def _speaker(self, e: Event) -> str:
        if e.actor.person_id == SELF_ID:
            return self.name
        if e.actor.display_name:
            return e.actor.display_name
        if e.actor.person_id:
            p = self.people.get(self.people.canonical(e.actor.person_id))
            if p and p.names:
                return p.names[0]
        return e.actor.platform_id or "群友"


def _useful_for_lexicon(e: Event) -> bool:
    if e.kind != "message":
        return False
    if e.meta.get("fiction") or e.meta.get("trpg_public") or e.meta.get("dice_command"):
        return False
    if e.meta.get("dice_result") or e.meta.get("file"):
        return False
    text = e.content.strip()
    if len(text) < 2:
        return False
    if text.startswith(("/", "／", ".r", "。r")):
        return False
    if _SKIP_CONTENT_RE.fullmatch(text):
        return False
    if text.startswith("[我发的"):
        return False
    return True


def _chunk_events(
    events: list[Event], *, max_messages: int, max_chars: int
) -> list[list[Event]]:
    batches: list[list[Event]] = []
    current: list[Event] = []
    chars = 0
    for e in events:
        size = min(len(e.content), 240) + 20
        if current and (len(current) >= max_messages or chars + size > max_chars):
            batches.append(current)
            current, chars = [], 0
        current.append(e)
        chars += size
    if current:
        batches.append(current)
    return batches


def _clean_text(raw: Any) -> str:
    return html.unescape(str(raw or "")).strip()


def _valid_kind(raw: Any) -> LexiconKind:
    return raw if raw in ("net_meme", "group_slang", "fandom_term") else "net_meme"


def _valid_policy(raw: Any) -> UsePolicy:
    return "light_echo" if raw == "light_echo" else "understand_only"
