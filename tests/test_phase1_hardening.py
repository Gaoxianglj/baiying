"""阶段 1 回归测试：并发安全、隐私隔离、数据一致性、括号配对解析与边界缺陷修复。"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np

from companion.bodies.qq.message import ImageRef, Incoming, image_marker
from companion.config import SkillsConfig, load_config
from companion.core.companion import Companion
from companion.core.sleep import Sleeper
from companion.fs import atomic_write_bytes, atomic_write_text
from companion.memory.events import Actor, Event
from companion.memory.index import Episode, Fact
from companion.memory.layout import MemoryLayout, commit_memory, init_memory
from companion.memory.lexicon import LexiconBook
from companion.models.gateway import _extract_json_text
from companion.models.sessions import ChatSessions
from companion.skills.base import Skill, SkillContext, SkillResult, Skills
from companion.web.server import ConsoleApp
from tests.fakes import FakeEmbedder, scripted_gateway

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _make_companion(tmp_path: Path, reply: str = "好") -> Companion:
    (tmp_path / "config.toml").write_text("", encoding="utf-8")
    cfg = load_config(tmp_path, environ={})
    init_memory(MemoryLayout(cfg.memory_dir), "白璎", git=False)
    gw, _ = scripted_gateway(lambda m, j: "{}" if j else reply)
    return Companion(cfg, gateway=gw, embedder=FakeEmbedder())


class _JsonSkill(Skill):
    name = "json_test"
    label = "测试"
    markers = {"筹备团": "【筹备团：JSON】"}

    def run(self, marker: str, arg: str, ctx: SkillContext) -> SkillResult:
        data = json.loads(arg)
        return SkillResult(f"ok:{data['name']}:{len(data['characters'])}")


def test_marker_balanced_json_array_and_strip():
    skills = Skills([_JsonSkill()], SkillsConfig())
    ctx = SkillContext("qq", "private:1", "p1", True, True)
    payload = '{"name":"雾港","characters":[{"person":"123","path":"[角色]a.md"}]}'
    text = f"我来整理一下 【筹备团：{payload}】"
    found = skills.find(text, ctx)
    assert found is not None
    before, skill, marker, arg = found
    assert before == "我来整理一下"
    assert marker == "筹备团"
    assert json.loads(arg)["characters"][0]["path"] == "[角色]a.md"
    assert skills.strip_markers(text) == "我来整理一下"


def test_private_fact_not_recalled_in_group_or_other_dm(tmp_path: Path):
    with _make_companion(tmp_path) as c:
        pa = c.people.ensure("qq", "1001", "甲")
        pb = c.people.ensure("qq", "1002", "乙")
        secret_fact = Fact(
            subject=pa,
            predicate="secret_plan",
            statement="甲悄悄告诉白璎他准备下周辞职去北海道开咖啡馆",
            valid_from=T0,
            channel="private:1001",
            importance=0.9,
        )
        c.index.add_fact(secret_fact, now=T0)
        c.sync_vectors()

        # 群聊中即使聊到相同关键词，也不能召回私聊来源的事实
        grp = c.context.build(
            person_id=pb,
            body="qq",
            channel="group:999",
            query="北海道 咖啡馆 辞职",
            now=T0 + timedelta(minutes=5),
        )
        assert not any(r.memory_id == secret_fact.id for r in grp.recalled)

        # 乙的私聊同样不能召回甲的私聊事实
        dm_b = c.context.build(
            person_id=pb,
            body="qq",
            channel="private:1002",
            query="北海道 咖啡馆 辞职",
            now=T0 + timedelta(minutes=5),
        )
        assert not any(r.memory_id == secret_fact.id for r in dm_b.recalled)

        # 甲本人私聊仍正常包含（作为常驻事实或召回）
        dm_a = c.context.build(
            person_id=pa,
            body="qq",
            channel="private:1001",
            query="北海道 咖啡馆 辞职",
            now=T0 + timedelta(minutes=5),
        )
        assert secret_fact.id in dm_a.standing_fact_ids


def test_people_bind_migrates_sqlite_memories(tmp_path: Path):
    with _make_companion(tmp_path) as c:
        p1 = c.people.ensure("qq", "111", "小明")
        p2 = c.people.ensure("minecraft", "Steve", "Steve")
        fact = Fact(
            subject=p2,
            predicate="hobby",
            statement="Steve 喜欢在矿洞建铁路",
            valid_from=T0,
            channel="world:main",
        )
        ep = Episode(
            started_at=T0,
            ended_at=T0 + timedelta(minutes=5),
            body="minecraft",
            channel="world:main",
            summary="和 Steve 一起修了铁路",
            participants=[p2, "self"],
        )
        c.index.add_fact(fact, now=T0)
        c.index.add_episode(ep, now=T0)

        c.people.bind("minecraft", "Steve", p1)
        assert any(f.id == fact.id for f in c.index.current_facts(p1))
        assert any(e.id == ep.id for e in c.index.episodes_with(p1))
        assert c.index.current_facts(p2) == []


def test_merge_duplicates_preserves_pinned_fact(tmp_path: Path):
    with _make_companion(tmp_path) as c:
        p1 = c.people.ensure("qq", "111", "小明")
        pinned = Fact(
            subject=p1,
            predicate="allergy",
            statement="小明对花生严重过敏",
            valid_from=T0,
            pinned=True,
        )
        newer_unpinned = Fact(
            subject=p1,
            predicate="allergy",
            statement="小明对花生严重过敏",
            valid_from=T0 + timedelta(hours=2),
            pinned=False,
        )
        c.index.add_fact(pinned, now=T0)
        c.index.add_fact(newer_unpinned, now=T0 + timedelta(hours=2))
        # 写入相同归一化向量确保 cosine == 1.0
        vec = np.ones((2, 4), dtype=np.float32)
        vec /= np.linalg.norm(vec, axis=1, keepdims=True)
        c.index.put_vectors(
            c.embedder.model or "fake",
            [("fact", pinned.id), ("fact", newer_unpinned.id)],
            vec,
        )
        merged = Sleeper(c)._merge_duplicates(T0 + timedelta(days=1))
        assert merged == 1
        remaining = c.index.current_facts(p1, "allergy")
        assert len(remaining) == 1
        assert remaining[0].id == pinned.id
        assert remaining[0].pinned is True


def test_forget_transitive_cascade(tmp_path: Path):
    with _make_companion(tmp_path) as c:
        p1 = c.people.ensure("qq", "111", "小明")
        e1 = Event(
            ts=T0,
            body="qq",
            channel="private:111",
            kind="message",
            actor=Actor(platform="qq", platform_id="111", person_id=p1),
            content="第一句",
        )
        c.log.append(e1)
        e2 = Event(
            ts=T0 + timedelta(seconds=10),
            body="qq",
            channel="private:111",
            kind="message",
            actor=Actor(platform="qq", platform_id="111", person_id=p1),
            content="第二句",
        )
        c.log.append(e2)
        # f1 引用 e1；f2 同时引用 e1、e2；f3 引用 e2 → 删除 f1 必须传递删除 f2 和 f3
        f1 = Fact(subject=p1, predicate="a", statement="一", valid_from=T0, event_ids=[e1.id])
        f2 = Fact(
            subject=p1, predicate="b", statement="二", valid_from=T0, event_ids=[e1.id, e2.id]
        )
        f3 = Fact(subject=p1, predicate="c", statement="三", valid_from=T0, event_ids=[e2.id])
        for f in (f1, f2, f3):
            c.index.add_fact(f, now=T0)
        mem_n, ev_n = c.forget([("fact", f1.id)])
        assert mem_n == 3
        assert ev_n == 2
        assert c.index.current_facts(p1) == []


def test_lexicon_wakes_dormant_on_observation(tmp_path: Path):
    book = LexiconBook(tmp_path / "lexicon")
    entry = book.upsert_active(term="沉睡旧梗", meaning="以前流行过", scope="global", now=T0)
    entry.status = "dormant"
    book._entries[entry.id] = entry
    book._save()

    woken, created = book.record_observation(
        term="沉睡旧梗", scope="group:1", now=T0 + timedelta(days=90)
    )
    assert created is False
    assert woken.status == "active"


def test_incoming_fill_no_placeholder_collision():
    inc = Incoming(
        text=f"{image_marker(0)} 和 {image_marker(1)}",
        images=[
            ImageRef(url="u0", file="", sticker=False),
            ImageRef(url="u1", file="", sticker=False),
        ],
    )
    # 第一张图的描述里恰好包含第二张图的占位符字面量，不能被二次替换
    filled = inc.fill([f"[图里写着 {image_marker(1)}]", "[猫]"])
    assert filled == f"[图里写着 {image_marker(1)}] 和 [猫]"


def test_chat_sessions_put_upsert_and_state_slot_replace(tmp_path: Path):
    sessions = ChatSessions(tmp_path / "sessions.sqlite")
    try:
        sessions.put("k1", "t1", "p1")
        sessions.put("k1", "t2", "p2")  # 不应抛 IntegrityError
        assert sessions.get("k1") == ("t2", "p2", False)
        sessions.complete("k1", "t2", ["state@persona=aaa", "e1"])
        assert not sessions.unseen("k1", "state@persona=aaa")
        sessions.complete("k1", "t2", ["state@persona=bbb"])
        assert sessions.unseen("k1", "state@persona=aaa")
        assert not sessions.unseen("k1", "state@persona=bbb")
        assert not sessions.unseen("k1", "e1")
    finally:
        sessions.close()


def test_extract_json_text_with_prose_and_fences():
    sample = '好的，结果如下：\n```json\n{"ok": true}\n```\n请查收'
    assert _extract_json_text(sample) == '{"ok": true}'
    assert _extract_json_text('说明文字 {"a": 1, "b": [2, 3]} 结束') == '{"a": 1, "b": [2, 3]}'


def test_console_shares_companion_lock_and_atomic_fs(tmp_path: Path):
    p = tmp_path / "atomic.txt"
    atomic_write_text(p, "hello")
    assert p.read_text("utf-8") == "hello"
    atomic_write_bytes(tmp_path / "b.bin", b"\x01\x02")
    assert (tmp_path / "b.bin").read_bytes() == b"\x01\x02"

    with _make_companion(tmp_path) as c:
        app = ConsoleApp(tmp_path, "tok", companion=c, owns_companion=False)
        assert app._lock is c.lock


def test_concurrent_commit_memory_safe(tmp_path: Path):
    layout = MemoryLayout(tmp_path / "memory")
    init_memory(layout, "白璎", git=True)
    errors: list[Exception] = []

    def worker(i: int) -> None:
        try:
            atomic_write_text(layout.self_dir / f"note-{i}.md", f"content {i}\n")
            commit_memory(layout, "白璎", f"commit {i}")
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
