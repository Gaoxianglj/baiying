"""`companion qq`：连接 NapCat，让白璎在 QQ 上活动。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from companion.bodies.qq.bot import QQBot
from companion.config import Config
from companion.core.companion import Companion
from companion.core.sleep import Sleeper
from companion.models.openai_compat import ModelError
from companion.runtime import AlreadyRunning, InstanceLock, run_dir, setup_logging, stop_flag

log = logging.getLogger(__name__)

EXIT_ALREADY_RUNNING = 3


def make_daily_runner(
    sleeper: Sleeper,
    *,
    clock: Callable[[], datetime] | None = None,
    retry_delay: timedelta = timedelta(minutes=30),
) -> Callable[[], bool]:
    """生成维护循环的每日回调：优先执行当天睡眠，已睡过但有漏记时补跑反思/日记。"""
    now_fn = clock or (lambda: datetime.now(UTC))
    retry_after: datetime | None = None

    def daily() -> bool:
        nonlocal retry_after
        now = now_fn()
        if sleeper.due(now):
            if retry_after is not None and now < retry_after:
                return False
            report = sleeper.run(now)
            log.info("睡眠完成：%s", report)
        elif sleeper.catch_up_due(now):
            if retry_after is not None and now < retry_after:
                return False
            report = sleeper.catch_up(now)
            log.info("补跑反思与日记完成：%s", report)
        else:
            retry_after = None
            return True

        done = not sleeper.due(now) and not sleeper.catch_up_due(now)
        retry_after = None if done else now_fn() + retry_delay
        return done

    return daily


def run_qq(
    config: Config,
    log_file: Path | None = None,
    *,
    with_web: bool = False,
    web_port: int = 8765,
) -> int:
    setup_logging(log_file)
    try:
        lock = InstanceLock(run_dir(config.data_dir) / "qq.lock").acquire()
    except AlreadyRunning as e:
        log.error("%s，不再重复启动", e)
        return EXIT_ALREADY_RUNNING
    # 停止标记由启停脚本创建和清理；这里只负责看见它就退出
    flag = stop_flag(config.data_dir, "qq")

    cfg = config.qq
    if cfg.access_token is None:
        log.warning("没有设置 NAPCAT_TOKEN：如果 NapCat 的 WebSocket 服务设了 token，会连接失败")
    if not cfg.groups:
        log.info("没有配置 QQ_GROUPS：只回复私聊，不进任何群")
    if not cfg.owner_accounts:
        log.warning("没有配置 QQ_OWNER_ACCOUNTS：跨平台绑定无法确认，/状态 不可用")

    try:
        with Companion(config) as companion:
            sleeper = Sleeper(companion)
            daily = make_daily_runner(sleeper)

            companion.tasks.interrupt_active()
            companion.trpg.recover_delivery()
            console = None
            if with_web:
                from companion.web.server import EmbeddedConsole

                try:
                    console = EmbeddedConsole(config.root, web_port, companion=companion)
                except (AlreadyRunning, OSError) as e:
                    log.warning("内嵌控制台启动跳过：%s（不影响 QQ 主程序运行）", e)
            bot = QQBot(companion, cfg, on_daily=daily)
            log.info("连接 NapCat：%s（按 Ctrl+C 或运行停止脚本退出）", cfg.ws_url)
            try:
                asyncio.run(_run_until_stopped(bot, flag))
            except KeyboardInterrupt:
                log.info("正在退出……")
            finally:
                bot.close()
                if console is not None:
                    console.close()
                try:
                    done = companion.extract_pending(force=True)
                    log.info("退出前整理了 %d 段会话", len(done))
                except ModelError as e:
                    log.error("退出前整理失败（下次启动会重试）：%s", e)
    finally:
        lock.release()
    return 0


async def _run_until_stopped(bot: QQBot, flag: Path) -> None:
    """运行机器人，直到出现停止标记文件。"""
    task = asyncio.create_task(bot.run())
    while not task.done():
        if flag.exists():
            log.info("收到停止信号，正在退出……")
            bot.c.tasks.interrupt_active()
            task.cancel()
            break
        await asyncio.sleep(1)
    with contextlib.suppress(asyncio.CancelledError):
        await task
