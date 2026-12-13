"""黑话与梗词典（Lexicon）：独立于个人事实与常驻表达风格的按需理解层。

设计原则：
- 存储：`memory/lexicon/entries.json`（权威结构化数据，进 git，支持热重载）
  与自动生成的 `memory/lexicon/lexicon.md`（人类可读快照，方便直接查阅）。
- 作用域：`global`（全网梗、ACGN/游戏术语）与 `group:<gid>`（群内专属黑话），严格隔离不同群。
- 检索：以词条/别名精确匹配为主（对短英文/单字做边界保护，防误伤普通词），
  复核艾宾浩斯遗忘曲线（forgetting.py）：过气梗自然淡忘，群里常刷的越记越牢。
- 人设阀门：`use_policy` 区分 `understand_only`（只听懂不主动说）与 `light_echo`（气氛合适才轻巧接半句）。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from companion.memory import forgetting

log = logging.getLogger(__name__)

LexiconKind = Literal["net_meme", "group_slang", "fandom_term"]
LexiconStatus = Literal["candidate", "active", "faded", "dormant", "muted"]
UsePolicy = Literal["understand_only", "light_echo"]

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_ASCII_WORD_RE = re.compile(r"^[0-9A-Za-z_+-]+$")
_DEFAULT_STABILITY_DAYS = 7.0
_MAX_EXAMPLES = 4
_MAX_ALIASES = 8


@dataclass
class LexiconEntry:
    id: str
    term: str
    scope: str = "global"  # "global" 或 "group:<gid>"
    kind: LexiconKind = "net_meme"
    aliases: list[str] = field(default_factory=list)
    meaning: str = ""
    usage_hint: str = ""
    use_policy: UsePolicy = "understand_only"
    status: LexiconStatus = "candidate"
    source: str = "group_context"  # web_search / group_context / live_search / manual
    needs_search: bool = True
    explicit_explanation: bool = False
    search_urls: list[str] = field(default_factory=list)
    examples: list[str] = field(default_factory=list)
    event_ids: list[str] = field(default_factory=list)
    seen_count: int = 1
    recall_count: int = 0
    importance: float = 0.5
    stability_days: float = _DEFAULT_STABILITY_DAYS
    pinned: bool = False
    first_seen_at: str = ""
    last_seen_at: str = ""
    last_recalled_at: str = ""
    last_search_at: str | None = None
    search_failed: bool = False

    def all_forms(self) -> list[str]:
        forms = [self.term, *self.aliases]
        return list(dict.fromkeys(f.strip() for f in forms if f and f.strip()))

    def retrievability(self, now: datetime) -> float:
        if self.pinned:
            return forgetting.PINNED_RETRIEVABILITY
        last = _parse_dt(self.last_recalled_at or self.last_seen_at or self.first_seen_at, now)
        return forgetting.retrievability(max(self.stability_days, 0.5), last, now)


@dataclass(frozen=True)
class MatchedLexicon:
    entry: LexiconEntry
    matched_form: str
    in_current: bool
    retrievability: float
    faded: bool
    score: float


def normalize_term(text: str) -> str:
    """规范化词条用于去重比较（去首尾空白、折叠内部空白、英文小写）。"""
    return " ".join(text.strip().split()).casefold()


def _term_pattern(form: str) -> re.Pattern[str] | None:
    s = form.strip()
    if not s:
        return None
    escaped = re.escape(s)
    # 纯字母数字（如 yygq / op / 666）：两侧不能紧贴字母或数字，防止 op 命中 open
    if _ASCII_WORD_RE.fullmatch(s):
        return re.compile(rf"(?<![0-9A-Za-z]){escaped}(?![0-9A-Za-z])", re.IGNORECASE)
    # 单字中文黑话（如“典”“绷”）：前后不能紧贴汉字，防止“经典”“绷带”误触发
    if len(s) == 1 and _CJK_RE.fullmatch(s):
        return re.compile(
            rf"(?<![\u3400-\u4dbf\u4e00-\u9fff]){escaped}(?![\u3400-\u4dbf\u4e00-\u9fff])"
        )
    return re.compile(escaped, re.IGNORECASE)


def _iso(dt: datetime | None = None) -> str:
    now = dt or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now.astimezone(UTC).isoformat(timespec="seconds")


def _parse_dt(raw: str | None, fallback: datetime) -> datetime:
    if not raw:
        return fallback
    try:
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    except ValueError:
        return fallback


class LexiconBook:
    """黑话与梗词典的持久化存储与匹配引擎。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = threading.RLock()
        self._entries: dict[str, LexiconEntry] = {}
        self._daily_searches: dict[str, int] = {}
        self._stamp: int | None = None
        self._patterns: dict[str, list[tuple[str, re.Pattern[str]]]] = {}
        self._reload_if_changed()

    @property
    def json_path(self) -> Path:
        return self.root / "entries.json"

    @property
    def markdown_path(self) -> Path:
        return self.root / "lexicon.md"

    def __len__(self) -> int:
        with self._lock:
            self._reload_if_changed()
            return len(self._entries)

    def get(self, entry_id: str) -> LexiconEntry | None:
        with self._lock:
            self._reload_if_changed()
            return self._entries.get(entry_id)

    def all(
        self,
        *,
        scope: str | None = None,
        statuses: tuple[LexiconStatus, ...] | None = None,
    ) -> list[LexiconEntry]:
        with self._lock:
            self._reload_if_changed()
            items = list(self._entries.values())
        if scope is not None:
            items = [e for e in items if e.scope == scope]
        if statuses is not None:
            items = [e for e in items if e.status in statuses]
        items.sort(key=lambda e: (e.pinned, e.seen_count + e.recall_count, e.last_seen_at), reverse=True)
        return items

    def find_by_term(
        self, term: str, *, scope: str | None = None, include_global: bool = True
    ) -> LexiconEntry | None:
        """按词条或别名查找（不区分大小写）。优先精确匹配目标作用域，再找 global。"""
        key = normalize_term(term)
        if not key:
            return None
        with self._lock:
            self._reload_if_changed()
            candidates = list(self._entries.values())
        exact_scope: LexiconEntry | None = None
        global_hit: LexiconEntry | None = None
        for entry in candidates:
            forms = {normalize_term(f) for f in entry.all_forms()}
            if key not in forms:
                continue
            if scope is None:
                return entry
            if entry.scope == scope:
                exact_scope = entry
                break
            if include_global and entry.scope == "global":
                global_hit = entry
        return exact_scope or global_hit

    def record_observation(
        self,
        *,
        term: str,
        scope: str,
        kind: LexiconKind = "net_meme",
        aliases: list[str] | None = None,
        inferred_meaning: str = "",
        usage_hint: str = "",
        use_policy: UsePolicy = "understand_only",
        needs_search: bool = True,
        explicit_explanation: bool = False,
        examples: list[str] | None = None,
        event_ids: list[str] | None = None,
        hits: int = 1,
        now: datetime | None = None,
    ) -> tuple[LexiconEntry, bool]:
        """登记一次在聊天中观察到的黑话/梗，返回（词条，是否新建）。"""
        term = " ".join(term.strip().split())
        if not term:
            raise ValueError("词条不能为空")
        hits = max(1, int(hits))
        now = now or datetime.now(UTC)
        now_s = _iso(now)
        with self._lock:
            self._reload_if_changed()
            existing = self.find_by_term(term, scope=scope, include_global=True)
            if existing is not None:
                # 若已有相同词条：累加次数、补别名与例句；淡忘的唤醒，muted 保持沉默
                existing.seen_count += hits
                existing.last_seen_at = now_s
                if existing.status in ("faded", "dormant"):
                    existing.status = "active"
                if existing.status in ("active", "faded"):
                    existing.stability_days = max(
                        existing.stability_days,
                        forgetting.stability_after_recall(existing.stability_days, 0.25),
                    )
                    existing.last_recalled_at = now_s
                if aliases:
                    self._merge_aliases(existing, aliases)
                if examples:
                    self._merge_examples(existing, examples)
                if event_ids:
                    for eid in event_ids:
                        if eid and eid not in existing.event_ids:
                            existing.event_ids.append(eid)
                    del existing.event_ids[:-32]
                if explicit_explanation:
                    existing.explicit_explanation = True
                if existing.status == "candidate":
                    if inferred_meaning and not existing.meaning:
                        existing.meaning = inferred_meaning.strip()[:160]
                    if usage_hint and not existing.usage_hint:
                        existing.usage_hint = usage_hint.strip()[:160]
                self._save()
                return existing, False

            entry = LexiconEntry(
                id=uuid4().hex[:12],
                term=term,
                scope=scope,
                kind=kind,
                aliases=_clean_aliases(term, aliases or []),
                meaning=inferred_meaning.strip()[:160],
                usage_hint=usage_hint.strip()[:160],
                use_policy=use_policy,
                status="candidate",
                source="group_context",
                needs_search=needs_search,
                explicit_explanation=explicit_explanation,
                examples=_clean_examples(examples or []),
                event_ids=list(dict.fromkeys(e for e in (event_ids or []) if e))[-32:],
                seen_count=hits,
                importance=0.55 if explicit_explanation else 0.45,
                stability_days=_DEFAULT_STABILITY_DAYS,
                first_seen_at=now_s,
                last_seen_at=now_s,
                last_recalled_at=now_s,
            )
            self._entries[entry.id] = entry
            self._save()
            return entry, True

    def upsert_active(
        self,
        *,
        term: str,
        meaning: str,
        scope: str = "global",
        kind: LexiconKind = "net_meme",
        aliases: list[str] | None = None,
        usage_hint: str = "",
        use_policy: UsePolicy = "understand_only",
        source: str = "manual",
        search_urls: list[str] | None = None,
        examples: list[str] | None = None,
        event_ids: list[str] | None = None,
        pinned: bool = False,
        now: datetime | None = None,
    ) -> LexiconEntry:
        """直接写入或更新一条已生效的词条（人工记梗、实时查懂、后台转正通用）。"""
        term = " ".join(term.strip().split())
        meaning = meaning.strip()[:200]
        if not term or not meaning:
            raise ValueError("词条和含义都不能为空")
        now = now or datetime.now(UTC)
        now_s = _iso(now)
        with self._lock:
            self._reload_if_changed()
            existing = self.find_by_term(term, scope=scope, include_global=(scope == "global"))
            if existing is None and scope == "global":
                # 若之前先作为某个群的 candidate 记过，升级为 global 时精确查找 candidate 合并避免重复
                norm = normalize_term(term)
                existing = next(
                    (
                        e
                        for e in self._entries.values()
                        if e.status == "candidate"
                        and norm in {normalize_term(f) for f in e.all_forms()}
                    ),
                    None,
                )
            if existing is not None:
                if existing.status == "muted" and source != "manual":
                    return existing
                existing.scope = scope
                existing.kind = kind
                existing.meaning = meaning
                if usage_hint.strip():
                    existing.usage_hint = usage_hint.strip()[:160]
                existing.use_policy = use_policy
                existing.status = "active"
                existing.source = source
                existing.needs_search = False
                existing.search_failed = False
                existing.last_seen_at = now_s
                existing.last_recalled_at = now_s
                if pinned:
                    existing.pinned = True
                if aliases:
                    self._merge_aliases(existing, aliases)
                if search_urls:
                    existing.search_urls = list(
                        dict.fromkeys([*existing.search_urls, *search_urls])
                    )[:3]
                if examples:
                    self._merge_examples(existing, examples)
                if event_ids:
                    for eid in event_ids:
                        if eid and eid not in existing.event_ids:
                            existing.event_ids.append(eid)
                    del existing.event_ids[:-32]
                existing.stability_days = max(existing.stability_days, _DEFAULT_STABILITY_DAYS)
                self._save()
                return existing

            entry = LexiconEntry(
                id=uuid4().hex[:12],
                term=term,
                scope=scope,
                kind=kind,
                aliases=_clean_aliases(term, aliases or []),
                meaning=meaning,
                usage_hint=usage_hint.strip()[:160],
                use_policy=use_policy,
                status="active",
                source=source,
                needs_search=False,
                search_urls=list(dict.fromkeys(u for u in (search_urls or []) if u))[:3],
                examples=_clean_examples(examples or []),
                event_ids=list(dict.fromkeys(e for e in (event_ids or []) if e))[-32:],
                seen_count=1,
                importance=0.8 if pinned else 0.55,
                stability_days=14.0 if pinned else _DEFAULT_STABILITY_DAYS,
                pinned=pinned,
                first_seen_at=now_s,
                last_seen_at=now_s,
                last_recalled_at=now_s,
            )
            self._entries[entry.id] = entry
            self._save()
            return entry

    def mark_search_attempt(
        self, entry_id: str, *, failed: bool, now: datetime | None = None
    ) -> None:
        now = now or datetime.now(UTC)
        with self._lock:
            self._reload_if_changed()
            entry = self._entries.get(entry_id)
            if entry is None:
                return
            entry.last_search_at = _iso(now)
            entry.search_failed = failed
            self._save()

    def mute(self, term_or_id: str, *, scope: str | None = None) -> LexiconEntry | None:
        """屏蔽某词条（不再注入，也不再被后台自动重新激活）。"""
        with self._lock:
            self._reload_if_changed()
            entry = self._entries.get(term_or_id) or self.find_by_term(
                term_or_id, scope=scope, include_global=True
            )
            if entry is None:
                return None
            entry.status = "muted"
            self._save()
            return entry

    def remove(self, term_or_id: str, *, scope: str | None = None) -> LexiconEntry | None:
        with self._lock:
            self._reload_if_changed()
            entry = self._entries.get(term_or_id) or self.find_by_term(
                term_or_id, scope=scope, include_global=True
            )
            if entry is None:
                return None
            self._entries.pop(entry.id, None)
            self._save()
            return entry

    # ---- 匹配与遗忘 ----

    def match(
        self,
        texts: list[str],
        *,
        channel: str,
        now: datetime | None = None,
        limit: int = 5,
    ) -> list[MatchedLexicon]:
        """扫描当前消息与近期对话，返回命中的有效黑话/梗。

        `texts[0]` 视为当前轮消息，命中有加权；`texts[1:]` 视为同频道最近几条上下文。
        """
        if not texts or limit <= 0:
            return []
        now = now or datetime.now(UTC)
        current = texts[0]
        combined_recent = "\n".join(texts[1:]) if len(texts) > 1 else ""
        with self._lock:
            self._reload_if_changed()
            snapshot = list(self._entries.values())
            patterns = dict(self._patterns)

        hits: list[MatchedLexicon] = []
        for entry in snapshot:
            if entry.status not in ("active", "faded") or not entry.meaning:
                continue
            if entry.scope != "global" and entry.scope != channel:
                continue
            r = entry.retrievability(now)
            if r < forgetting.DORMANT_BELOW:
                continue
            matched_form = ""
            in_current = False
            for form, pat in patterns.get(entry.id, ()):
                if current and pat.search(current):
                    matched_form = form
                    in_current = True
                    break
                if not matched_form and combined_recent and pat.search(combined_recent):
                    matched_form = form
            if not matched_form:
                continue
            # 群内专属梗在同群里比泛化词更有语境价值；当前消息直接提及权重更高
            scope_bonus = 1.25 if entry.scope == channel else 1.0
            current_bonus = 1.5 if in_current else 1.0
            length_bonus = 1.0 + min(len(matched_form), 8) * 0.05
            freq_bonus = 1.0 + min(entry.seen_count + entry.recall_count, 20) * 0.02
            score = r * scope_bonus * current_bonus * length_bonus * freq_bonus
            hits.append(
                MatchedLexicon(
                    entry=entry,
                    matched_form=matched_form,
                    in_current=in_current,
                    retrievability=r,
                    faded=r < forgetting.FADED_BELOW,
                    score=score,
                )
            )
        hits.sort(key=lambda h: h.score, reverse=True)
        deduped: list[MatchedLexicon] = []
        seen_forms: set[str] = set()
        for hit in hits:
            key = normalize_term(hit.matched_form)
            if key in seen_forms:
                continue
            seen_forms.add(key)
            deduped.append(hit)
            if len(deduped) >= limit:
                break
        return deduped

    def mark_recalled(self, entry_id: str, now: datetime | None = None) -> None:
        self.mark_recalled_many([entry_id], now=now)

    def mark_recalled_many(self, entry_ids: list[str], now: datetime | None = None) -> None:
        """批量更新多条被命中的黑话回忆计数，单次原子落盘，不重编译正则、不重写 Markdown。"""
        if not entry_ids:
            return
        now = now or datetime.now(UTC)
        now_s = _iso(now)
        with self._lock:
            self._reload_if_changed()
            changed = False
            status_changed = False
            for entry_id in dict.fromkeys(entry_ids):
                entry = self._entries.get(entry_id)
                if entry is None:
                    continue
                entry.recall_count += 1
                entry.stability_days = forgetting.stability_after_recall(
                    entry.stability_days, entry.importance
                )
                entry.last_recalled_at = now_s
                if entry.status == "faded":
                    entry.status = "active"
                    status_changed = True
                changed = True
            if changed:
                self._save(rebuild_patterns=False, write_markdown=status_changed)

    def decay(self, now: datetime | None = None) -> tuple[int, int]:
        """按艾宾浩斯遗忘曲线更新词条状态，返回（新淡忘数，新沉睡数）。"""
        now = now or datetime.now(UTC)
        faded = dormant = 0
        changed = False
        with self._lock:
            self._reload_if_changed()
            for entry in self._entries.values():
                if entry.pinned or entry.status not in ("active", "faded"):
                    continue
                r = entry.retrievability(now)
                if r < forgetting.DORMANT_BELOW:
                    entry.status = "dormant"
                    dormant += 1
                    changed = True
                elif r < forgetting.FADED_BELOW and entry.status == "active":
                    entry.status = "faded"
                    faded += 1
                    changed = True
            if changed:
                self._save()
        return faded, dormant

    def redact_events(self, event_ids: set[str]) -> int:
        """与 /忘掉 联动：移除指向已删事件的出处；若群内私梗失去全部出处则一并删除。"""
        if not event_ids:
            return 0
        removed = 0
        changed = False
        with self._lock:
            self._reload_if_changed()
            to_delete: list[str] = []
            for eid, entry in self._entries.items():
                if not (event_ids & set(entry.event_ids)):
                    continue
                entry.event_ids = [x for x in entry.event_ids if x not in event_ids]
                changed = True
                if not entry.event_ids and entry.scope != "global" and entry.source != "manual":
                    to_delete.append(eid)
            for eid in to_delete:
                self._entries.pop(eid, None)
                removed += 1
            if changed:
                self._save()
        return removed

    # ---- 每日后台查梗限额 ----

    def searches_today(self, now: datetime | None = None) -> int:
        day = (now or datetime.now(UTC)).astimezone().date().isoformat()
        with self._lock:
            self._reload_if_changed()
            return int(self._daily_searches.get(day, 0))

    def can_search_today(self, limit: int, now: datetime | None = None) -> bool:
        return limit > 0 and self.searches_today(now) < limit

    def record_search_quota(self, now: datetime | None = None) -> int:
        now = now or datetime.now(UTC)
        day = now.astimezone().date().isoformat()
        with self._lock:
            self._reload_if_changed()
            # 只保留近 14 天的计数，避免文件无谓增长
            cutoff = (now.astimezone().date() - timedelta(days=14)).isoformat()
            self._daily_searches = {
                k: v for k, v in self._daily_searches.items() if k >= cutoff
            }
            self._daily_searches[day] = int(self._daily_searches.get(day, 0)) + 1
            self._save()
            return self._daily_searches[day]

    def pending_candidates(
        self,
        *,
        min_seen: int,
        retry_failed_days: int,
        now: datetime | None = None,
    ) -> list[LexiconEntry]:
        """筛选已达到观察门槛、且不在搜索失败冷却期的候选词条。"""
        now = now or datetime.now(UTC)
        cooldown = timedelta(days=max(retry_failed_days, 1))
        with self._lock:
            self._reload_if_changed()
            items = list(self._entries.values())
        ready: list[LexiconEntry] = []
        for entry in items:
            if entry.status != "candidate":
                continue
            if not entry.explicit_explanation and entry.seen_count < min_seen:
                continue
            if entry.search_failed and entry.last_search_at:
                last = _parse_dt(entry.last_search_at, now)
                if now - last < cooldown:
                    continue
            ready.append(entry)
        ready.sort(key=lambda e: (e.explicit_explanation, e.seen_count, e.last_seen_at), reverse=True)
        return ready

    def counts(self) -> dict[str, int]:
        with self._lock:
            self._reload_if_changed()
            entries = list(self._entries.values())
        return {
            "active": sum(1 for e in entries if e.status == "active"),
            "candidate": sum(1 for e in entries if e.status == "candidate"),
            "faded": sum(1 for e in entries if e.status == "faded"),
            "dormant": sum(1 for e in entries if e.status == "dormant"),
            "muted": sum(1 for e in entries if e.status == "muted"),
            "total": len(entries),
        }

    # ---- 内部持久化与快照渲染 ----

    def _rebuild_patterns(self) -> None:
        compiled: dict[str, list[tuple[str, re.Pattern[str]]]] = {}
        for eid, entry in self._entries.items():
            pats: list[tuple[str, re.Pattern[str]]] = []
            # 较长的词形优先匹配
            for form in sorted(entry.all_forms(), key=len, reverse=True):
                pat = _term_pattern(form)
                if pat is not None:
                    pats.append((form, pat))
            compiled[eid] = pats
        self._patterns = compiled

    def _reload_if_changed(self) -> None:
        try:
            stamp = self.json_path.stat().st_mtime_ns
        except FileNotFoundError:
            if self._stamp is not None:
                self._entries.clear()
                self._daily_searches.clear()
                self._patterns.clear()
                self._stamp = None
            return
        except OSError:
            return
        if stamp != self._stamp and self._load():
            self._stamp = stamp

    def _load(self) -> bool:
        text: str | None = None
        for attempt in range(3):
            try:
                text = self.json_path.read_text("utf-8")
                break
            except FileNotFoundError:
                self._entries = {}
                self._daily_searches = {}
                self._patterns = {}
                return True
            except OSError as e:
                if attempt < 2:
                    time.sleep(0.03)
                    continue
                log.warning("暂时无法读取黑话词典（%s），保留当前内存状态", e)
                return False
        if text is None:
            return True
        data = json.loads(text)
        entries: dict[str, LexiconEntry] = {}
        for raw in data.get("entries", []):
            if not isinstance(raw, dict) or not raw.get("id") or not raw.get("term"):
                continue
            entry = _entry_from_dict(raw)
            entries[entry.id] = entry
        self._entries = entries
        self._daily_searches = {
            str(k): int(v) for k, v in (data.get("daily_searches") or {}).items()
        }
        self._rebuild_patterns()
        return True

    def _save(self, *, rebuild_patterns: bool = True, write_markdown: bool = True) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "daily_searches": self._daily_searches,
            "entries": [
                asdict(e)
                for e in sorted(
                    self._entries.values(),
                    key=lambda x: (x.scope != "global", x.scope, x.status, -x.seen_count, x.term),
                )
            ],
        }
        _atomic_write(self.json_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        if write_markdown:
            _atomic_write(self.markdown_path, self._render_markdown())
        if rebuild_patterns:
            self._rebuild_patterns()
        self._stamp = self.json_path.stat().st_mtime_ns

    def _render_markdown(self) -> str:
        """同步输出一份人类友好的 Markdown 词典快照，便于直接阅读和 git diff。"""
        lines = [
            "# 黑话与梗词典",
            "",
            "> 本文件由 `entries.json` 自动生成，方便阅读与核对；"
            "如需手动精修，可直接编辑 `entries.json` 或在聊天中用 `/记梗` `/忘梗`。",
            "",
        ]
        by_scope: dict[str, list[LexiconEntry]] = {}
        for entry in self._entries.values():
            by_scope.setdefault(entry.scope, []).append(entry)

        scopes = sorted(by_scope, key=lambda s: (s != "global", s))
        policy_label = {"understand_only": "只听懂", "light_echo": "可轻巧接半句"}
        status_label = {
            "active": "有效",
            "candidate": "观察中",
            "faded": "淡忘中",
            "dormant": "沉睡",
            "muted": "已屏蔽",
        }
        for scope in scopes:
            title = "全网通用梗与术语（global）" if scope == "global" else f"群聊专属黑话（{scope}）"
            lines.append(f"## {title}")
            lines.append("")
            items = sorted(
                by_scope[scope],
                key=lambda e: (
                    {"active": 0, "faded": 1, "candidate": 2, "dormant": 3, "muted": 4}[e.status],
                    -e.seen_count,
                    e.term,
                ),
            )
            for e in items:
                aliases = f"（别名：{'、'.join(e.aliases)}）" if e.aliases else ""
                tag = f"{status_label[e.status]}｜{policy_label[e.use_policy]}｜见 {e.seen_count} 次"
                if e.pinned:
                    tag += "｜已钉住"
                meaning = e.meaning or "（待查明）"
                hint = f" 用法：{e.usage_hint}" if e.usage_hint else ""
                lines.append(f"- **{e.term}**{aliases} [{tag}]：{meaning}{hint}")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    @staticmethod
    def _merge_aliases(entry: LexiconEntry, new_aliases: list[str]) -> None:
        seen = {normalize_term(entry.term)} | {normalize_term(a) for a in entry.aliases}
        for raw in new_aliases:
            clean = " ".join(raw.strip().split())
            key = normalize_term(clean)
            if clean and key not in seen and len(entry.aliases) < _MAX_ALIASES:
                entry.aliases.append(clean)
                seen.add(key)

    @staticmethod
    def _merge_examples(entry: LexiconEntry, new_examples: list[str]) -> None:
        for raw in new_examples:
            clean = " ".join(raw.strip().split())[:140]
            if clean and clean not in entry.examples:
                entry.examples.append(clean)
        if len(entry.examples) > _MAX_EXAMPLES:
            entry.examples = entry.examples[-_MAX_EXAMPLES:]


def _clean_aliases(term: str, aliases: list[str]) -> list[str]:
    base = normalize_term(term)
    out: list[str] = []
    seen = {base}
    for raw in aliases:
        clean = " ".join(str(raw).strip().split())
        key = normalize_term(clean)
        if clean and key not in seen and len(out) < _MAX_ALIASES:
            out.append(clean)
            seen.add(key)
    return out


def _clean_examples(examples: list[str]) -> list[str]:
    out: list[str] = []
    for raw in examples:
        clean = " ".join(str(raw).strip().split())[:140]
        if clean and clean not in out:
            out.append(clean)
    return out[-_MAX_EXAMPLES:]


def _entry_from_dict(raw: dict[str, Any]) -> LexiconEntry:
    allowed = set(LexiconEntry.__dataclass_fields__)
    cleaned = {k: v for k, v in raw.items() if k in allowed}
    return LexiconEntry(**cleaned)


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        for attempt in range(3):
            try:
                tmp.replace(path)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.03)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
