"""黑话与梗词典（Lexicon）：存储、匹配、遗忘、静默查梗沉淀、离线潜水学习与 QQ 指令。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
from pydantic import SecretStr

from companion.config import FallbackConfig, LexiconConfig, SearchSkillConfig, load_config
from companion.core.companion import Companion
from companion.core.lexicon_learn import LexiconLearner, looks_like_slang_search
from companion.core.sleep import Sleeper
from companion.memory import MemoryLayout, init_memory
from companion.memory.events import Actor, Event
from companion.memory.lexicon import LexiconBook
from companion.models.usage import UsageLedger
from companion.skills import SkillContext
from companion.skills.search import WebSearch
from tests.fakes import FakeEmbedder, scripted_gateway

T0 = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def _ev(
    channel: str,
    content: str,
    *,
    account: str = "u1",
    name: str = "阿明",
    pid: str = "p1",
    ts: datetime = T0,
) -> Event:
    return Event(
        body="qq",
        channel=channel,
        kind="message",
        actor=Actor(platform="qq", platform_id=account, person_id=pid, display_name=name),
        content=content,
        ts=ts,
    )


def test_lexicon_storage_matching_boundaries_and_scopes(tmp_path):
    book = LexiconBook(tmp_path / "lexicon")
    book.upsert_active(
        term="哈基米",
        meaning="原指蜂蜜水，现常用来泛指可爱的小猫或萌物",
        scope="global",
        aliases=["hajimi"],
        use_policy="light_echo",
        source="manual",
        now=T0,
    )
    book.upsert_active(
        term="op",
        meaning="动画片头曲或某游戏玩家圈层戏称",
        scope="global",
        use_policy="understand_only",
        source="manual",
        now=T0,
    )
    book.upsert_active(
        term="典",
        meaning="经典/典中典的简写，常带调侃语气",
        scope="global",
        use_policy="understand_only",
        source="manual",
        now=T0,
    )
    book.upsert_active(
        term="老王炸厨房",
        meaning="本群调侃老王做饭翻车的内部梗",
        scope="group:100",
        kind="group_slang",
        use_policy="light_echo",
        source="group_context",
        now=T0,
    )

    # JSON 与人类可读 Markdown 快照同步生成
    assert book.json_path.is_file()
    md = book.markdown_path.read_text("utf-8")
    assert "哈基米" in md and "老王炸厨房" in md and "group:100" in md

    # 别名命中
    hits = book.match(["今天路边碰到一只超可爱的 Hajimi"], channel="group:200", now=T0)
    assert [h.entry.term for h in hits] == ["哈基米"]

    # 短英文边界保护：open 不误触发 op；独立词 op 能命中
    assert book.match(["请帮我 open 这个文件"], channel="group:200", now=T0) == []
    hits_op = book.match(["这首新番 op 真好听"], channel="group:200", now=T0)
    assert [h.entry.term for h in hits_op] == ["op"]

    # 单字中文边界保护：“经典文学”不误触发“典”；独立“典！”能命中
    assert book.match(["我最近在读经典文学"], channel="group:200", now=T0) == []
    hits_dian = book.match(["典！这也太真实了"], channel="group:200", now=T0)
    assert [h.entry.term for h in hits_dian] == ["典"]

    # 群内专属黑话严格隔离
    assert book.match(["今天又是老王炸厨房的一天"], channel="group:200", now=T0) == []
    hits_g100 = book.match(["今天又是老王炸厨房的一天"], channel="group:100", now=T0)
    assert [h.entry.term for h in hits_g100] == ["老王炸厨房"]

    # 重载验证
    reloaded = LexiconBook(tmp_path / "lexicon")
    assert len(reloaded) == 4


def test_lexicon_forgetting_recall_and_mute(tmp_path):
    book = LexiconBook(tmp_path / "lexicon")
    e1 = book.upsert_active(term="过气梗", meaning="测试衰减", scope="global", now=T0)
    e2 = book.upsert_active(term="常驻梗", meaning="测试钉住", scope="global", pinned=True, now=T0)

    # 10 天后：普通词条衰减进入 faded，pinned 保持 active
    faded, dormant = book.decay(T0 + timedelta(days=10))
    assert faded == 1 and dormant == 0
    assert book.get(e1.id).status == "faded"
    assert book.get(e2.id).status == "active"

    # 被回忆后恢复 active 且稳定度提升
    old_s = book.get(e1.id).stability_days
    book.mark_recalled(e1.id, now=T0 + timedelta(days=10))
    after = book.get(e1.id)
    assert after.status == "active" and after.stability_days > old_s

    # 很久没人提则沉睡
    _, dormant2 = book.decay(T0 + timedelta(days=90))
    assert dormant2 == 1
    assert book.get(e1.id).status == "dormant"
    assert book.match(["过气梗"], channel="group:1", now=T0 + timedelta(days=90)) == []

    # muted 不再匹配，且后台观察不会重新激活
    book.mute("常驻梗")
    assert book.match(["常驻梗"], channel="group:1", now=T0) == []
    book.record_observation(term="常驻梗", scope="global", now=T0)
    assert book.get(e2.id).status == "muted"


def test_live_silent_search_learns_and_reuses_lexicon(tmp_path):
    """拟真闭环：遇不懂的梗 -> 静默【搜索】-> 自然回答 -> 自动记入词典 -> 下轮直接命中。"""
    (tmp_path / "config.toml").write_text(
        "[models.subscription]\nenabled = false\nnative_tools = false\n", encoding="utf-8"
    )
    config = load_config(tmp_path, environ={})
    layout = MemoryLayout(config.memory_dir)
    init_memory(layout, "白璎", git=False)
    (layout.self_dir / "seed.md").write_text(
        "# 种子\n\n- 我叫白璎，是一个温柔安静的文学少女 AI。\n", "utf-8"
    )

    search_queries: list[str] = []

    def fake_search_transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        search_queries.append(body["query"])
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "尊嘟假嘟是什么梗",
                        "url": "https://meme.example/zundujiadu",
                        "summary": "尊嘟假嘟是网络流行语，“真的假的”的卖萌谐音说法。",
                        "site_name": "梗百科",
                    }
                ]
            },
        )

    web_search = WebSearch(
        SearchSkillConfig(enabled=True, in_groups=True),
        FallbackConfig(api_key=SecretStr("sk-test")),
        UsageLedger(tmp_path / "usage.jsonl"),
        transport=httpx.MockTransport(fake_search_transport),
    )

    chat_calls = 0

    def handler(messages, json_mode):
        nonlocal chat_calls
        if json_mode:
            # 实时查梗沉淀结构化抽取
            return json.dumps(
                {
                    "is_slang": True,
                    "term": "尊嘟假嘟",
                    "aliases": ["尊嘟", "假嘟"],
                    "kind": "net_meme",
                    "meaning": "“真的假的”的卖萌谐音网络用语，表达惊讶或半信半疑",
                    "usage_hint": "轻松俏皮语境，听懂即可，熟络时偶可轻巧接半句",
                    "use_policy": "light_echo",
                },
                ensure_ascii=False,
            )
        chat_calls += 1
        # 第 1 轮首次生成：静默调用【搜索】，前面不写过渡语
        if chat_calls == 1:
            return "【搜索：尊嘟假嘟 什么梗】"
        # 第 1 轮拿到搜索结果后自然回复
        if chat_calls == 2:
            assert any("卖萌谐音" in m.content for m in messages)
            return "原来是“真的假的”呀，听起来还挺可爱的。"
        # 第 2 轮：词典已注入上下文，直接回答不再搜索
        assert "【当前对话涉及的黑话与梗" in messages[0].content
        assert "尊嘟假嘟" in messages[0].content
        return "真的呀，刚学会这个词呢。"

    gateway, _ = scripted_gateway(handler)
    with Companion(config, gateway=gateway, embedder=FakeEmbedder(), skills=[web_search]) as c:
        interim_sent: list[str] = []
        ev1 = c.observe(
            body="qq",
            channel="group:99",
            account="u1",
            text="白璎，尊嘟假嘟啊",
            display_name="小明",
            now=T0,
        )
        ctx = SkillContext(
            "qq", "group:99", ev1.actor.person_id or "p1", private=False, owner=False, now=T0
        )
        reply1 = c.respond(ev1, now=T0, skill_ctx=ctx, on_interim=interim_sent.append)

        # 静默查梗：没有往群里发“我查一下”
        assert interim_sent == []
        assert search_queries == ["尊嘟假嘟 什么梗"]
        assert "原来是" in reply1.text

        # 已自动落盘进黑话词典
        entry = c.lexicon.find_by_term("尊嘟假嘟")
        assert entry is not None
        assert entry.status == "active"
        assert entry.source == "live_search"
        assert entry.scope == "global"
        assert c.lexicon.markdown_path.is_file()

        # 第 2 轮再次提到：直接命中词典注入，不再调用搜索
        ev2 = c.observe(
            body="qq",
            channel="group:99",
            account="u1",
            text="白璎你真的学会尊嘟假嘟了？",
            display_name="小明",
            now=T0 + timedelta(minutes=2),
        )
        reply2 = c.respond(ev2, now=T0 + timedelta(minutes=2), skill_ctx=ctx)
        assert len(search_queries) == 1  # 没有第二次搜索
        assert len(reply2.bundle.matched_lexicon) == 1
        assert c.lexicon.get(entry.id).recall_count == 1


def test_offline_learning_and_backfill_pipeline(tmp_path):
    """离线潜水发现 + 观察门槛 + DeepSeek Search 查全网梗 + 群聊上下文归纳群内私梗。"""
    (tmp_path / "config.toml").write_text("", encoding="utf-8")
    config = load_config(tmp_path, environ={})
    layout = MemoryLayout(config.memory_dir)
    init_memory(layout, "白璎", git=False)

    searched: list[str] = []

    def fake_search(query: str) -> tuple[str, list[str]]:
        searched.append(query)
        if "牢大" in query:
            return (
                "搜索“牢大”的结果：\n1. 牢大是什么梗（梗百科）\n   https://example.com/laoda\n"
                "   网络玩梗用语，原指科比，常与冰红茶、直升机等谐音地狱笑话一起出现。",
                ["https://example.com/laoda"],
            )
        return "", []

    def handler(messages, json_mode):
        sys_text = messages[0].content
        user_text = messages[1].content
        if "整理群聊里出现的" in sys_text:
            return json.dumps(
                {
                    "terms": [
                        {
                            "term": "牢大",
                            "aliases": [],
                            "kind": "net_meme",
                            "inferred_meaning": "",
                            "usage_hint": "网络梗，先听懂",
                            "use_policy": "understand_only",
                            "needs_search": True,
                            "explicit_explanation": False,
                            "sources": ["E1", "E2"],
                        },
                        {
                            "term": "阿强鸽了",
                            "aliases": ["强鸽"],
                            "kind": "group_slang",
                            "inferred_meaning": "调侃群友阿强经常放鸽子",
                            "usage_hint": "本群内部调侃，听懂就好",
                            "use_policy": "light_echo",
                            "needs_search": False,
                            "explicit_explanation": False,
                            "sources": ["E3", "E4"],
                        },
                    ]
                },
                ensure_ascii=False,
            )
        if "核实并整理一条网络梗" in sys_text:
            assert "冰红茶" in user_text
            return json.dumps(
                {
                    "understood": True,
                    "scope": "global",
                    "kind": "net_meme",
                    "term": "牢大",
                    "aliases": [],
                    "meaning": "网络玩梗称呼，常伴随地狱笑话，仅听懂语境即可",
                    "usage_hint": "涉及地狱笑话，只听懂不主动玩",
                    "use_policy": "understand_only",
                },
                ensure_ascii=False,
            )
        if "归纳一条【群内专属黑话" in sys_text:
            return json.dumps(
                {
                    "understood": True,
                    "meaning": "群友之间调侃阿强经常约好了又放鸽子的内部梗",
                    "usage_hint": "气氛轻松时可轻巧附和半句",
                    "use_policy": "light_echo",
                    "aliases": ["强鸽"],
                },
                ensure_ascii=False,
            )
        return "{}"

    gateway, _ = scripted_gateway(handler)
    from companion.memory.people import PeopleRegistry

    people = PeopleRegistry(layout)
    book = LexiconBook(layout.lexicon_dir)
    learner = LexiconLearner(
        persona_name="白璎",
        gateway=gateway,
        book=book,
        people=people,
        config=LexiconConfig(min_seen_to_learn=2, daily_search_limit=5),
        search_fn=fake_search,
    )

    events = [
        _ev("group:888", "这杯冰红茶直接给牢大续上了", name="甲", ts=T0),
        _ev("group:888", "别老玩牢大梗了哈哈", name="乙", ts=T0 + timedelta(minutes=1)),
        _ev("group:888", "今天打本阿强鸽了", name="甲", ts=T0 + timedelta(minutes=2)),
        _ev("group:888", "又是强鸽，阿强鸽了三次了", name="丙", ts=T0 + timedelta(minutes=3)),
    ]

    rep = learner.backfill_groups(events, now=T0, max_searches=5, min_seen=2)
    assert rep.observed_new == 2
    assert rep.searched == 1
    assert set(rep.activated) == {"牢大", "阿强鸽了"}
    assert len(searched) == 1 and "牢大" in searched[0]

    laoda = book.find_by_term("牢大")
    assert laoda is not None and laoda.scope == "global" and laoda.use_policy == "understand_only"
    ge = book.find_by_term("强鸽", scope="group:888")
    assert ge is not None and ge.scope == "group:888" and ge.source == "group_context"

    # /忘掉 联动：删除群内私梗的全部出处事件后，私梗被清理；全网梗不受影响
    removed = book.redact_events({events[2].id, events[3].id})
    assert removed == 1
    assert book.find_by_term("阿强鸽了", scope="group:888") is None
    assert book.find_by_term("牢大") is not None


def test_looks_like_slang_search_filter():
    assert looks_like_slang_search("尊嘟假嘟 什么梗", "搜索结果：网络流行语")
    assert looks_like_slang_search("哈基米", "1. 哈基米（B站）网络热梗，指可爱小猫")
    assert not looks_like_slang_search("北京明天天气", "1. 北京天气预报 晴 18度")
    assert not looks_like_slang_search("xxx 什么梗", "搜索“xxx 什么梗”没有找到结果。")


def test_sleeper_decays_lexicon(tmp_path):
    (tmp_path / "config.toml").write_text("", encoding="utf-8")
    config = load_config(tmp_path, environ={})
    layout = MemoryLayout(config.memory_dir)
    init_memory(layout, "白璎", git=False)

    gateway, _ = scripted_gateway(lambda m, j: "{}" if j else "今天很安静。")
    with Companion(config, gateway=gateway, embedder=FakeEmbedder()) as c:
        e = c.lexicon.upsert_active(
            term="旧热梗", meaning="很久以前流行的词", scope="global", now=T0
        )
        report = Sleeper(c).run(now=T0 + timedelta(days=12))
        assert report.lexicon_faded == 1
        assert c.lexicon.get(e.id).status == "faded"
