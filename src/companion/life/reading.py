"""每日读书的防重复轮换与“喜欢的书”整轮更新。

- 每天生成安排时，把最近读过的篇目与本轮作家进度交给模型，限制同一位作家连读天数；
- 若模型仍挑了超期连读的作家或最近刚读完的篇目，提示后重试一次；
- 当【读书与品味】里列出的作家已经全部轮完一轮，自动换上一批新的喜欢作家并写回 preferences.md。
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from companion.life.days import DayBook, day_key
from companion.models.gateway import ModelGateway
from companion.models.openai_compat import ChatMessage, ModelError

READING_CYCLE_META = "life:reading_cycle"
MAX_AUTHOR_STREAK = 4
MIN_LAST_AUTHOR_DAYS = 2
RECENT_READING_DAYS = 21
BOOTSTRAP_LOOKBACK_DAYS = 60
MAX_PAST_AUTHORS = 24

_SECTION_TITLE = "## 读书与品味"
_DRINK_HINTS = ("想象中的饮品", "饮品", "乌龙", "热茶", "温水")
_CUES = ("喜欢", "偏爱", "爱读", "常读", "作家", "作者", "诗人")
_TRANSITION_CUES = ("开始读", "接着读", "改读", "换读", "转读")
_NON_AUTHOR_WORDS = (
    "小说",
    "散文",
    "诗歌",
    "诗词",
    "随笔",
    "作品",
    "读物",
    "杂志",
    "文章",
    "书",
    "饮品",
    "乌龙",
    "热茶",
    "温水",
    "咖啡",
    "天气",
    "词语",
    "细节",
    "风格",
)

REFRESH_AUTHORS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "prose_authors": {"type": "array", "items": {"type": "string"}},
        "poets": {"type": "array", "items": {"type": "string"}},
        "book_line": {"type": "string"},
    },
    "required": ["prose_authors", "poets", "book_line"],
    "additionalProperties": False,
}

REFRESH_AUTHORS_PROMPT = """你是{name}。你在【读书与品味】里写下的这批喜欢的作家，
最近已经全都读过一轮了。
请结合【核心种子】和【现有喜好】，替自己换上一批新的常读作家与诗人，输出 json。
要求：
- 贴合你温柔、安静、有书卷气的审美，可选散文、现当代文学、外国文学、自然观察或古典诗词，
  也可参考【最近聊到过的书】。
- prose_authors 写 3～4 位散文或小说作家，poets 写 2 位诗人或词人；名字写规范人名，不带书名号。
- 尽量避开【当前书单】和【之前轮换过的作家】，至少要有 3 位新名字，换一换口味。
- book_line 写成一句自然的话，以“读的书：”开头，列出这批新作家与新诗人
  （保留“也偶尔看看推理小说和现代小说”之类的个人小习惯也可以）。
json 格式：
{{"prose_authors": ["...", "..."], "poets": ["...", "..."], "book_line": "读的书：..."}}"""


@dataclass
class ReadingCycle:
    cycle_start: str = ""
    completed: list[str] = field(default_factory=list)
    past_authors: list[str] = field(default_factory=list)
    round: int = 1

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str | None) -> ReadingCycle | None:
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        return cls(
            cycle_start=str(data.get("cycle_start") or ""),
            completed=[str(x) for x in data.get("completed") or [] if str(x).strip()],
            past_authors=[str(x) for x in data.get("past_authors") or [] if str(x).strip()],
            round=max(1, int(data.get("round") or 1)),
        )


@dataclass
class ReadingState:
    authors: list[str]
    completed: list[str]
    unread: list[str]
    recent: list[tuple[str, str]]
    recent_titles: list[str]
    current_author: str | None
    current_streak: int
    must_switch_from: str | None
    suggested_next: str | None
    cycle_complete: bool
    cycle: ReadingCycle


def _reading_section_lines(preferences_text: str) -> list[str]:
    lines = preferences_text.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == _SECTION_TITLE:
            body: list[str] = []
            for item in lines[i + 1 :]:
                if item.startswith("## "):
                    break
                body.append(item)
            return body
    return []


def extract_reading_authors(preferences_text: str) -> list[str]:
    """从 preferences.md 的【读书与品味】小节提取喜欢的作家/诗人名单。"""
    authors: list[str] = []
    seen: set[str] = set()
    for raw in _reading_section_lines(preferences_text):
        line = raw.strip()
        if not line.startswith("- "):
            continue
        text = line[2:].strip()
        if any(hint in text for hint in _DRINK_HINTS):
            continue
        text = re.sub(r"〔[^〕]*〕", "", text)
        text = re.sub(r"[（(][^）)]*[）)]", "", text)
        for clause in re.split(r"[；;。]", text):
            match_pos = -1
            match_len = 0
            for cue in _CUES:
                idx = clause.rfind(cue)
                if idx >= match_pos:
                    match_pos = idx
                    match_len = len(cue)
            if match_pos < 0:
                continue
            tail = clause[match_pos + match_len :]
            for token in re.split(r"[、，,和与及/]", tail):
                name = token.strip(" \t《》「」“”\"'：:的")
                if not (2 <= len(name) <= 16):
                    continue
                if any(bad in name for bad in _NON_AUTHOR_WORDS):
                    continue
                if name not in seen:
                    seen.add(name)
                    authors.append(name)
    return authors


def extract_book_titles(reading: str) -> list[str]:
    return re.findall(r"《([^《》]{1,30})》", reading)


def matched_authors(reading: str, authors: list[str]) -> list[str]:
    return [a for a in authors if a in reading]


def active_author(reading: str, authors: list[str]) -> str | None:
    """判断一条 reading 里正在读的作家（有“接着读/开始读”时优先看后半段）。"""
    best_pos = -1
    best_len = 0
    for cue in _TRANSITION_CUES:
        idx = reading.rfind(cue)
        if idx >= best_pos:
            best_pos = idx
            best_len = len(cue)
    if best_pos >= 0:
        tail = reading[best_pos + best_len :]
        tail_hits = matched_authors(tail, authors)
        if tail_hits:
            return tail_hits[-1]
    hits = matched_authors(reading, authors)
    return hits[-1] if hits else None


def replace_reading_line(preferences_text: str, new_line: str) -> str:
    """只替换【读书与品味】里的书单条目，其余小节保持原样。"""
    clean = new_line.strip()
    if clean.startswith("- "):
        clean = clean[2:].strip()
    bullet = f"- {clean}"
    lines = preferences_text.splitlines()
    sec_start: int | None = None
    sec_end = len(lines)
    for i, line in enumerate(lines):
        if line.strip() == _SECTION_TITLE:
            sec_start = i
            for j in range(i + 1, len(lines)):
                if lines[j].startswith("## "):
                    sec_end = j
                    break
            break
    if sec_start is None:
        base = preferences_text.rstrip()
        return (base + "\n\n" if base else "") + f"{_SECTION_TITLE}\n\n{bullet}\n"

    for i in range(sec_start + 1, sec_end):
        stripped = lines[i].strip()
        if not stripped.startswith("- "):
            continue
        if any(hint in stripped for hint in _DRINK_HINTS):
            continue
        if "读的书" in stripped or "喜欢" in stripped or "偏爱" in stripped:
            lines[i] = bullet
            return "\n".join(lines).rstrip() + "\n"

    insert_at = sec_start + 1
    while insert_at < sec_end and not lines[insert_at].strip():
        insert_at += 1
    if insert_at == sec_start + 1:
        lines.insert(insert_at, "")
        insert_at += 1
    lines.insert(insert_at, bullet)
    return "\n".join(lines).rstrip() + "\n"


def recent_readings(
    days: DayBook, now: datetime, *, lookback_days: int
) -> list[tuple[str, str]]:
    """从旧到新返回最近 lookback_days 天（不含今天）的 reading 记录。"""
    today = day_key(now, days.start_hour)
    out: list[tuple[str, str]] = []
    for back in range(lookback_days, 0, -1):
        key = (today - timedelta(days=back)).isoformat()
        plan = days.load(key).get("plan")
        if isinstance(plan, dict):
            reading = str(plan.get("reading") or "").strip()
            if reading:
                out.append((key, reading))
    return out


def analyze_reading_state(
    days: DayBook,
    now: datetime,
    preferences_text: str,
    saved_cycle: ReadingCycle | None,
) -> ReadingState:
    authors = extract_reading_authors(preferences_text)
    recent = recent_readings(days, now, lookback_days=RECENT_READING_DAYS)
    history = recent_readings(days, now, lookback_days=BOOTSTRAP_LOOKBACK_DAYS)

    if saved_cycle is None:
        cycle_start = history[0][0] if history else days.key(now)
        cycle = ReadingCycle(cycle_start=cycle_start, completed=[], past_authors=[], round=1)
        scan_history = history
    else:
        cycle = ReadingCycle(
            cycle_start=saved_cycle.cycle_start,
            completed=list(saved_cycle.completed),
            past_authors=list(saved_cycle.past_authors),
            round=saved_cycle.round,
        )
        scan_history = [
            item for item in history if not cycle.cycle_start or item[0] >= cycle.cycle_start
        ]

    completed_set = {a for a in cycle.completed if a in authors}
    for _, text in scan_history:
        completed_set.update(matched_authors(text, authors))
    completed = [a for a in authors if a in completed_set]
    unread = [a for a in authors if a not in completed_set]

    current_author = active_author(recent[-1][1], authors) if recent else None
    current_streak = 0
    if current_author is not None:
        for _, text in reversed(recent):
            act = active_author(text, authors)
            if act == current_author or (act is None and current_author in text):
                current_streak += 1
            else:
                break

    must_switch_from = (
        current_author
        if (current_author is not None and current_streak >= MAX_AUTHOR_STREAK)
        else None
    )
    suggested_next = unread[0] if unread else None

    cycle_complete = False
    if len(authors) >= 2 and not unread:
        latest_text = recent[-1][1] if recent else ""
        after_done = latest_text.split("读完")[-1] if "读完" in latest_text else ""
        finished_latest = "读完" in latest_text and not any(
            cue in after_done for cue in ("接着读", "开始读")
        )
        cycle_complete = (
            current_author is None
            or current_streak >= MIN_LAST_AUTHOR_DAYS
            or finished_latest
        )

    titles: list[str] = []
    seen_titles: set[str] = set()
    for _, text in recent:
        for title in extract_book_titles(text):
            if title not in seen_titles:
                seen_titles.add(title)
                titles.append(title)

    return ReadingState(
        authors=authors,
        completed=completed,
        unread=unread,
        recent=recent,
        recent_titles=titles,
        current_author=current_author,
        current_streak=current_streak,
        must_switch_from=must_switch_from,
        suggested_next=suggested_next,
        cycle_complete=cycle_complete,
        cycle=cycle,
    )


def render_reading_guidance(state: ReadingState) -> str:
    if not state.authors and not state.recent:
        return ""
    lines: list[str] = []
    if state.recent:
        unique_recent: list[str] = []
        for _, text in state.recent:
            if not unique_recent or unique_recent[-1] != text:
                unique_recent.append(text)
        lines.append("最近读过的（已读完的篇目不要再循环回头读）：")
        for item in unique_recent[-12:]:
            lines.append(f"- {item}")
    if state.authors:
        lines.append(f"当前书单里的作家/诗人：{'、'.join(state.authors)}")
        if state.completed:
            lines.append(f"本轮已读过：{'、'.join(state.completed)}")
        if state.unread:
            lines.append(f"本轮还没轮到：{'、'.join(state.unread)}")
    if state.must_switch_from:
        target = state.suggested_next or "书单里其他没轮到的作家"
        lines.append(
            f"【强制换作家】你已经连续 {state.current_streak} 天在读“{state.must_switch_from}”了，"
            f"今天必须换一位别的作家（优先从本轮还没轮到的作家里选，比如“{target}”），不要再继续读{state.must_switch_from}。"
        )
    elif state.unread:
        lines.append(
            f"如果前一本已经读完，请顺手换到本轮还没轮到的作家（如：{state.unread[0]}）。"
        )
    return "\n".join(lines)


def reading_violation(reading: str, state: ReadingState) -> str | None:
    """检查新生成的 reading 是否违反“禁止超期连读同一作家”或“禁止重复近期已读篇目”。"""
    if state.must_switch_from:
        act = active_author(reading, state.authors)
        picked_unread = any(u in reading for u in state.unread)
        if act == state.must_switch_from or (
            state.must_switch_from in reading and not picked_unread
        ):
            target = state.suggested_next or "其他本轮未读作家"
            return (
                f"已经连续 {state.current_streak} 天读“{state.must_switch_from}”了，"
                f"不能再继续安排{state.must_switch_from}，请改读“{target}”或其他作家。"
            )

    check_text = reading
    if "读完" in reading:
        best_pos = -1
        best_len = 0
        for cue in _TRANSITION_CUES:
            idx = reading.rfind(cue)
            if idx >= best_pos:
                best_pos = idx
                best_len = len(cue)
        if best_pos >= 0:
            check_text = reading[best_pos + best_len :]

    yesterday_titles = set(extract_book_titles(state.recent[-1][1])) if state.recent else set()
    recent_title_set = set(state.recent_titles)
    for title in extract_book_titles(check_text):
        if title in recent_title_set and title not in yesterday_titles:
            return f"最近 {RECENT_READING_DAYS} 天内已经读过《{title}》，请换一本没读过的新作品。"
    return None


def _clean_names(raw: Any, limit: int) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        name = str(item or "").strip(" \t《》「」“”\"'：:")
        if not (2 <= len(name) <= 16):
            continue
        if any(bad in name for bad in _NON_AUTHOR_WORDS):
            continue
        if name not in seen:
            seen.add(name)
            out.append(name)
        if len(out) >= limit:
            break
    return out


def refresh_favorite_authors(
    gateway: ModelGateway,
    *,
    name: str,
    seed: str,
    preferences_text: str,
    state: ReadingState,
    recent_memories: str = "",
) -> tuple[str, list[str], ReadingCycle]:
    """整轮作家都读完后，生成一批新的喜欢作家/诗人并更新 preferences.md 文本。"""
    past_all = list(dict.fromkeys([*state.cycle.past_authors, *state.authors]))
    user = (
        f"【核心种子】\n{seed.strip() or '（无）'}\n\n"
        f"【现有喜好】\n{preferences_text.strip() or '（无）'}\n\n"
        f"【当前书单】\n{'、'.join(state.authors)}\n\n"
        f"【之前轮换过的作家】\n{'、'.join(past_all) or '（无）'}"
    )
    if recent_memories.strip():
        user += f"\n\n【最近聊到过的书】\n{recent_memories.strip()}"

    data, _ = gateway.chat_json(
        [
            ChatMessage("system", REFRESH_AUTHORS_PROMPT.format(name=name)),
            ChatMessage("user", user),
        ],
        REFRESH_AUTHORS_SCHEMA,
        purpose="reflect",
    )
    prose = _clean_names(data.get("prose_authors"), 4)
    poets = _clean_names(data.get("poets"), 2)
    new_authors = list(dict.fromkeys([*prose, *poets]))
    if len(new_authors) < 3:
        raise ModelError("更新书单时返回的作家数量不足")
    old_set = set(state.authors)
    if sum(1 for a in new_authors if a not in old_set) < 2:
        raise ModelError("更新书单时新作家太少")

    raw_line = " ".join(str(data.get("book_line") or "").split()).strip()
    if not raw_line.startswith("读的书："):
        raw_line = ""
    if raw_line:
        parsed = extract_reading_authors(f"{_SECTION_TITLE}\n\n- {raw_line}")
        if not all(a in parsed for a in new_authors):
            raw_line = ""
    if not raw_line:
        if prose and poets:
            raw_line = (
                f"读的书：喜欢{'、'.join(prose)}；诗里偏爱{'、'.join(poets)}；"
                "也偶尔看看推理小说和现代小说。"
            )
        else:
            raw_line = f"读的书：喜欢{'、'.join(new_authors)}；也偶尔看看推理小说和现代小说。"

    new_preferences = replace_reading_line(preferences_text, raw_line)
    past = list(dict.fromkeys([*state.cycle.past_authors, *state.authors]))[-MAX_PAST_AUTHORS:]
    new_cycle = ReadingCycle(
        cycle_start="",
        completed=[],
        past_authors=past,
        round=state.cycle.round + 1,
    )
    return new_preferences, new_authors, new_cycle
