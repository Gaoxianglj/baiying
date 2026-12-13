"""命令行入口：`companion` 或 `python -m companion`。"""

import argparse
import json
from pathlib import Path

from companion import __version__
from companion.config import ConfigError, load_config
from companion.memory import (
    MemoryFormatError,
    MemoryLayout,
    PeopleError,
    PeopleRegistry,
    init_memory,
    load_manifest,
)
from companion.models.openai_compat import ModelError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="companion", description="长期记忆 AI 伙伴")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--root", type=Path, default=None, help="项目根目录（默认当前目录）")
    parser.add_argument("--log-file", type=Path, default=None, help="同时把日志写进这个文件")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("config", help="显示生效的配置（密钥打码）")

    init = sub.add_parser("init", help="创建记忆文件夹（已有文件不会被覆盖）")
    init.add_argument("--no-git", action="store_true", help="不为记忆文件夹做 git 版本记录")

    people = sub.add_parser("people", help="人物表与跨平台身份绑定")
    people_sub = people.add_subparsers(dest="people_command", required=True)
    people_sub.add_parser("list", help="列出所有人和他们的账号")
    add = people_sub.add_parser("add", help="新建一个人")
    add.add_argument("person_id", help="小写字母、数字、- 或 _，如 xiang")
    add.add_argument("--name", required=True, help="显示名，如 小明")
    bind = people_sub.add_parser("bind", help="把某平台账号绑到某人（视为你的确认）")
    bind.add_argument("platform", help="qq / minecraft / ...")
    bind.add_argument("account", help="QQ 号或 MC 玩家名")
    bind.add_argument("person_id")

    chat = sub.add_parser("chat", help="在命令行里和伙伴聊天")
    chat.add_argument("--as", dest="person_id", required=True, help="你的 person_id，如 xiang")
    chat.add_argument("--name", help="第一次使用时的显示名")
    chat.add_argument(
        "--backend",
        default="auto",
        choices=["auto", "subscription", "fallback", "local"],
        help="优先使用的模型后端（默认 auto：订阅 → 兜底 API → 本地）",
    )

    extract = sub.add_parser("extract", help="把已结束的会话整理成记忆")
    extract.add_argument("--force", action="store_true", help="不等空闲，立刻整理所有未整理的对话")

    sub.add_parser("status", help="模型后端状态、本月花费与记忆数量")
    qq = sub.add_parser("qq", help="连接 NapCat，在 QQ 上运行")
    qq.add_argument(
        "--with-web",
        action="store_true",
        help="同时在同一进程内启动本机控制台网页（省去独立控制台进程）",
    )
    qq.add_argument("--web-port", type=int, default=8765, help="内嵌控制台端口（默认 8765）")
    web = sub.add_parser("web", help="打开本机控制台网页：查看状态、调整设置、管理记忆")
    web.add_argument("--port", type=int, default=8765)
    web.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    web.add_argument("--new-token", action="store_true", help="换一个新的访问令牌（旧链接失效）")
    sub.add_parser("sleep", help="立刻做一次“睡眠”：整理、遗忘、合并、反思、写日记")

    lex = sub.add_parser("lexicon", help="黑话与梗词典：查看、回溯群聊总结、核验候选项")
    lex_sub = lex.add_subparsers(dest="lexicon_command", required=True)
    lex_list = lex_sub.add_parser("list", help="列出词典词条")
    lex_list.add_argument("--scope", default=None, help="过滤作用域，如 global 或 group:123")
    lex_list.add_argument("--all", action="store_true", help="包含观察中、沉睡、已屏蔽词条")
    lex_bf = lex_sub.add_parser("backfill", help="回溯历史群聊消息总结黑话并用 DeepSeek 查证")
    lex_bf.add_argument("--channel", default=None, help="只处理指定群，如 group:826445390")
    lex_bf.add_argument("--max-searches", type=int, default=30, help="最多联网搜索几次")
    lex_bf.add_argument("--min-seen", type=int, default=1, help="至少出现几次才触发核验")
    lex_bf.add_argument(
        "--backend", default="auto", choices=["auto", "subscription", "fallback", "local"]
    )
    lex_res = lex_sub.add_parser("resolve", help="核验已记录的候选黑话")
    lex_res.add_argument("--max-searches", type=int, default=20, help="最多联网搜索几次")
    lex_res.add_argument("--min-seen", type=int, default=None, help="覆盖最低出现次数门槛")
    lex_res.add_argument(
        "--backend", default="auto", choices=["auto", "subscription", "fallback", "local"]
    )

    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0

    try:
        config = load_config(args.root)
        layout = MemoryLayout(config.memory_dir)
        if args.command == "config":
            print(json.dumps(config.model_dump(mode="json"), ensure_ascii=False, indent=2))
        elif args.command == "init":
            created = init_memory(layout, config.persona.name, git=not args.no_git)
            print(f"记忆文件夹：{config.memory_dir}")
            print(f"新建 {len(created)} 个文件" if created else "已存在，未改动任何文件")
        elif args.command == "people":
            load_manifest(layout)
            _people(PeopleRegistry(layout), args)
        elif args.command == "chat":
            from companion.chat_cli import run_chat

            return run_chat(config, args.person_id, args.name, args.backend)
        elif args.command == "extract":
            from companion.core.companion import Companion

            with Companion(config) as c:
                done = c.extract_pending(force=args.force)
                facts = sum(len(x.facts) for x in done)
                print(f"整理了 {len(done)} 段会话，{facts} 条新事实")
        elif args.command == "web":
            from companion.web.server import run_web

            return run_web(
                config.root,
                args.port,
                not args.no_browser,
                log_file=args.log_file,
                rotate_token=args.new_token,
            )
        elif args.command == "qq":
            from companion.bodies.qq.runner import run_qq

            return run_qq(
                config,
                log_file=args.log_file,
                with_web=args.with_web,
                web_port=args.web_port,
            )
        elif args.command == "sleep":
            from companion.core.companion import Companion
            from companion.core.sleep import Sleeper

            with Companion(config) as c:
                report = Sleeper(c).run()
            extras = []
            if report.identity_reflected:
                extras.append("自我认知")
            if report.preferences_reflected:
                extras.append("喜好与习惯")
            if report.style_reflected:
                extras.append("表达风格")
            if report.familiarity_updated:
                extras.append(f"{len(report.familiarity_updated)} 个人的熟络度与说话方式")
            journal_text = "、".join(report.journals) if report.journals else report.journal
            print(
                f"整理 {report.extracted} 段会话；淡忘 {report.faded}、沉睡 {report.dormant}；"
                f"合并 {report.merged} 条重复事实；更新了 {len(report.people_reflected)} 个人的档案"
                + (f"、{'、'.join(extras)}" if extras else "")
                + (f"；日记：{journal_text}" if journal_text else "")
            )
            for err in report.errors:
                print(f"  出错：{err}")
        elif args.command == "lexicon":
            from companion.core.companion import Companion

            with Companion(config) as c:
                if args.lexicon_command == "list":
                    statuses = None if args.all else ("active", "faded")
                    items = c.lexicon.all(scope=args.scope, statuses=statuses)
                    if not items:
                        print("黑话词典暂无匹配词条")
                    for e in items:
                        print(
                            f"[{e.status}/{e.scope}/{e.use_policy}] {e.term}"
                            f"（见 {e.seen_count} 次）：{e.meaning or '（待查明）'}"
                        )
                elif args.lexicon_command == "backfill":
                    c.gateway.prefer = args.backend
                    rep = c.backfill_lexicon(
                        channel=args.channel,
                        max_searches=args.max_searches,
                        min_seen=args.min_seen,
                        progress=print,
                    )
                    print(
                        f"回溯完成：扫描 {rep.batches} 批，新增候选 {rep.observed_new}，"
                        f"更新 {rep.observed_updated}，联网搜索 {rep.searched} 次，"
                        f"生效 {len(rep.activated)} 条，未查明 {len(rep.search_failed)} 条"
                    )
                    for err in rep.errors:
                        print(f"  出错：{err}")
                elif args.lexicon_command == "resolve":
                    c.gateway.prefer = args.backend
                    rep = c.lexicon_learner.resolve_candidates(
                        max_searches=args.max_searches,
                        min_seen=args.min_seen,
                    )
                    print(
                        f"核验完成：联网搜索 {rep.searched} 次，生效 {len(rep.activated)} 条，"
                        f"未查明 {len(rep.search_failed)} 条"
                    )
                    for err in rep.errors:
                        print(f"  出错：{err}")
        elif args.command == "status":
            from companion.core.companion import Companion

            with Companion(config) as c:
                for s in c.gateway.status():
                    print(f"{'●' if s.available else '○'} {s.name}：{s.detail}")
                n = c.index.counts()
                print(
                    f"记忆：{n['episodes']} 段经历，{n['facts']} 条有效事实"
                    f"（另有 {n['superseded_facts']} 条已更新的旧事实），"
                    f"{len(c.people.list())} 个人"
                )
    except (ConfigError, MemoryFormatError, PeopleError, ModelError) as e:
        print(f"错误：{e}")
        return 1
    return 0


def _people(registry: PeopleRegistry, args: argparse.Namespace) -> None:
    if args.people_command == "list":
        people = registry.list()
        if not people:
            print("还没有任何人")
        for person in people:
            accounts = "，".join(
                f"{platform}:{account}"
                for platform, accounts in person.accounts.items()
                for account in accounts
            )
            print(f"{person.person_id}\t{' / '.join(person.names)}\t{accounts or '（无账号）'}")
    elif args.people_command == "add":
        person = registry.create(args.person_id, args.name)
        print(f"已新建：{person.person_id}（{args.name}）")
    elif args.people_command == "bind":
        registry.bind(args.platform, args.account, args.person_id)
        print(f"已绑定：{args.platform}:{args.account} → {args.person_id}")


if __name__ == "__main__":
    raise SystemExit(main())
