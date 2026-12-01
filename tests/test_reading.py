"""每日读书防重复轮换与整轮更新喜好书单的测试。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from companion.config import load_config
from companion.core.companion import Companion
from companion.life.days import SLOT_NAMES, DayPlan
from companion.life.reading import (
    READING_CYCLE_META,
    ReadingCycle,
    analyze_reading_state,
    extract_reading_authors,
    replace_reading_line,
)
from companion.memory import MemoryLayout, init_memory
from tests.fakes import FakeEmbedder, scripted_gateway

REAL_PREFS = (
    "# 白璎 的喜好与习惯\n\n"
    "> 次核心层：随每周反思审视（没有充分依据时保持原样），也可在控制台手动修改。\n\n"
    "## 穿搭与随身物\n\n"
    "- 想象里常穿月白色的长裙。\n\n"
    "## 读书与品味\n\n"
    "- 读的书：喜欢汪曾祺，川端康成，海明威和太宰治；诗里偏爱李商隐和纳兰性德；"
    "也偷偷看推理小说和现代小说，被发现会有点不好意思。\n"
    "- 想象中的饮品：白桃乌龙。\n\n"
    "## 喜欢与不喜欢\n\n"
    "- 喜欢的：下雪天、雨声。\n"
)


def _local(year: int, month: int, day: int, hour: int = 12) -> datetime:
    return datetime(year, month, day, hour, 0).astimezone()


def _plan_json(reading: str) -> str:
    return json.dumps(
        {
            "mood": "安安静静的",
            "reading": reading,
            "slots": {name: f"{name}在看书" for name in SLOT_NAMES},
            "small_things": ["窗外有光"],
        },
        ensure_ascii=False,
    )


def _set_past_reading(c: Companion, when: datetime, reading: str) -> None:
    c.life.days.set_plan(
        when,
        DayPlan(
            mood="平静",
            reading=reading,
            slots={name: "看书" for name in SLOT_NAMES},
            small_things=[],
        ),
    )


@pytest.fixture
def comp(tmp_path):
    (tmp_path / "config.toml").write_text("", encoding="utf-8")
    config = load_config(tmp_path, environ={})
    init_memory(MemoryLayout(config.memory_dir), "白璎", git=False)
    calls: list[list[str]] = []
    holder: dict[str, Companion] = {}

    def brain(messages, json_mode):
        sys_text = messages[0].content
        user_text = messages[-1].content
        calls.append([sys_text, user_text])
        return holder["c"].brain_fn(messages, json_mode)  # type: ignore[attr-defined]

    gateway, _ = scripted_gateway(brain)
    c = Companion(config, gateway=gateway, embedder=FakeEmbedder())
    holder["c"] = c
    c.calls = calls  # type: ignore[attr-defined]
    c.brain_fn = lambda m, j: _plan_json("默认书")  # type: ignore[attr-defined]
    yield c
    c.close()


def test_extract_reading_authors_parses_real_preferences_format():
    authors = extract_reading_authors(REAL_PREFS)
    assert authors == ["汪曾祺", "川端康成", "海明威", "太宰治", "李商隐", "纳兰性德"]


def test_replace_reading_line_preserves_other_sections():
    new_line = "读的书：喜欢沈从文、周作人、契诃夫；诗里偏爱苏轼、辛弃疾。"
    updated = replace_reading_line(REAL_PREFS, new_line)
    assert f"- {new_line}" in updated
    assert "汪曾祺" not in updated
    assert "## 穿搭与随身物\n\n- 想象里常穿月白色的长裙。" in updated
    assert "- 想象中的饮品：白桃乌龙。" in updated
    assert "## 喜欢与不喜欢\n\n- 喜欢的：下雪天、雨声。" in updated


def test_reading_streak_forces_author_switch_and_retries_stubborn_model(comp):
    prefs = (
        "# 白璎 的喜好与习惯\n\n## 读书与品味\n\n"
        "- 读的书：喜欢汪曾祺，川端康成，海明威。\n"
    )
    (comp.layout.self_dir / "preferences.md").write_text(prefs, encoding="utf-8")

    now = _local(2026, 11, 30, 8)
    for back in range(4, 0, -1):
        _set_past_reading(comp, now - timedelta(days=back), f"汪曾祺《人间草木》第{back}天")

    attempts = {"n": 0}

    def stubborn_then_switch(messages, json_mode):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return _plan_json("接着读汪曾祺《葡萄月令》")
        return _plan_json("开始读川端康成《雪国》")

    comp.brain_fn = stubborn_then_switch
    plan = comp.life.ensure_plan(now)
    assert plan is not None
    assert "川端康成" in plan.reading
    assert attempts["n"] == 2
    assert "【强制换作家】" in comp.calls[0][1]
    assert "不能再继续安排汪曾祺" in comp.calls[1][1]


def test_repeated_recent_book_title_triggers_retry(comp):
    prefs = (
        "# 白璎 的喜好与习惯\n\n## 读书与品味\n\n"
        "- 读的书：喜欢汪曾祺，川端康成。\n"
    )
    (comp.layout.self_dir / "preferences.md").write_text(prefs, encoding="utf-8")

    now = _local(2026, 11, 30, 8)
    _set_past_reading(comp, now - timedelta(days=5), "汪曾祺《昆明的雨》")
    _set_past_reading(comp, now - timedelta(days=1), "川端康成《雪国》")

    attempts = {"n": 0}

    def repeat_then_new(messages, json_mode):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return _plan_json("读完《雪国》，接着读汪曾祺《昆明的雨》")
        return _plan_json("读完《雪国》，开始读汪曾祺《受戒》")

    comp.brain_fn = repeat_then_new
    plan = comp.life.ensure_plan(now)
    assert plan is not None
    assert "《受戒》" in plan.reading
    assert attempts["n"] == 2
    assert "《昆明的雨》" in comp.calls[1][1]


def test_full_cycle_completion_refreshes_favorite_authors_and_updates_preferences(comp):
    prefs = (
        "# 白璎 的喜好与习惯\n\n"
        "## 穿搭与随身物\n\n- 月白色长裙。\n\n"
        "## 读书与品味\n\n"
        "- 读的书：喜欢汪曾祺，川端康成，海明威。\n"
        "- 想象中的饮品：白桃乌龙。\n"
    )
    (comp.layout.self_dir / "preferences.md").write_text(prefs, encoding="utf-8")

    now = _local(2026, 11, 30, 8)
    _set_past_reading(comp, now - timedelta(days=5), "汪曾祺《人间草木》")
    _set_past_reading(comp, now - timedelta(days=4), "川端康成《雪国》")
    _set_past_reading(comp, now - timedelta(days=2), "海明威《老人与海》")
    _set_past_reading(comp, now - timedelta(days=1), "接着读海明威《老人与海》")

    def refresh_and_plan(messages, json_mode):
        sys_text = messages[0].content
        if "替自己换上一批新的常读作家与诗人" in sys_text:
            return json.dumps(
                {
                    "prose_authors": ["沈从文", "契诃夫", "周作人"],
                    "poets": ["苏轼", "姜夔"],
                    "book_line": "读的书：喜欢沈从文、契诃夫、周作人；诗里偏爱苏轼和姜夔。",
                },
                ensure_ascii=False,
            )
        return _plan_json("开始读沈从文《边城》")

    comp.brain_fn = refresh_and_plan
    plan = comp.life.ensure_plan(now)
    assert plan is not None and "沈从文" in plan.reading

    new_prefs = (comp.layout.self_dir / "preferences.md").read_text("utf-8")
    assert "沈从文" in new_prefs and "苏轼" in new_prefs
    assert "月白色长裙" in new_prefs and "白桃乌龙" in new_prefs

    cycle = ReadingCycle.from_json(comp.index.get_meta(READING_CYCLE_META))
    assert cycle is not None
    assert cycle.round == 2
    assert cycle.completed == ["沈从文"]
    assert set(["汪曾祺", "川端康成", "海明威"]).issubset(set(cycle.past_authors))


def test_final_author_not_cut_off_on_first_day(comp):
    prefs = (
        "# 白璎 的喜好与习惯\n\n## 读书与品味\n\n"
        "- 读的书：喜欢汪曾祺，川端康成，海明威。\n"
    )
    now = _local(2026, 11, 30, 8)
    _set_past_reading(comp, now - timedelta(days=3), "汪曾祺《人间草木》")
    _set_past_reading(comp, now - timedelta(days=2), "川端康成《雪国》")
    _set_past_reading(comp, now - timedelta(days=1), "海明威《老人与海》")

    state = analyze_reading_state(comp.life.days, now, prefs, saved_cycle=None)
    assert state.unread == []
    assert state.current_author == "海明威"
    assert state.current_streak == 1
    assert not state.cycle_complete
