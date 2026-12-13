"""按配置组装模型网关与 embedding 客户端。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from companion.config import Config
from companion.models.agy_backend import (
    AGY_IMAGE_INSTRUCTIONS,
    AGY_LIFE_INSTRUCTIONS,
    AgyBackend,
)
from companion.models.codex_app_server import CodexAppServerBackend, talk_only_overrides
from companion.models.gateway import ModelGateway, PricedBackend, SubscriptionBackend
from companion.models.openai_compat import ModelError, OpenAICompatClient
from companion.models.sessions import ChatSessions
from companion.models.usage import UsageLedger


def _build_subscription_backend(
    config: Config,
    provider: str,
    *,
    name: str,
    sessions: ChatSessions | None,
    task_mode: bool,
) -> SubscriptionBackend:
    sub_cfg = config.models.subscription
    if provider == "agy":
        agy_dir = config.data_dir / ("agy-task" if task_mode else "agy")
        app_data = f"{sub_cfg.agy_app_data_dir}-task" if task_mode else sub_cfg.agy_app_data_dir
        return AgyBackend.from_agy(
            sub_cfg.agy_command,
            agy_dir,
            app_data_dir=app_data,
            model=sub_cfg.agy_model,
            effort=sub_cfg.agy_effort,
            timeout=sub_cfg.timeout_seconds,
            name=name,
            sessions=sessions,
            persistent_chats=sub_cfg.persistent_chats or task_mode,
            recover_pending=task_mode,
            enable_native_tools=sub_cfg.native_tools,
        )
    return CodexAppServerBackend.from_codex(
        sub_cfg.codex_command,
        config.data_dir / "codex",
        codex_home=sub_cfg.codex_home,
        model=sub_cfg.model,
        effort=sub_cfg.effort,
        timeout=sub_cfg.timeout_seconds,
        name=name,
        sessions=sessions,
        persistent_chats=sub_cfg.persistent_chats or task_mode,
        recover_pending=task_mode,
    )


def build_gateway(config: Config, *, task_mode: bool = False,
                  session_store: Path | None = None) -> ModelGateway:
    sub_cfg = config.models.subscription
    subscription: SubscriptionBackend | None = None
    subscription_error: str | None = None
    backup_subscription: SubscriptionBackend | None = None
    backup_subscription_error: str | None = None
    if not sub_cfg.enabled:
        subscription_error = "配置中已关闭"
    else:
        sessions: ChatSessions | None = None
        try:
            sessions = ChatSessions(
                session_store
                or config.data_dir / "run" / (
                    "task-sessions.sqlite" if task_mode else "chat-sessions.sqlite"
                )
            )
        except sqlite3.Error as e:
            subscription_error = str(e)
        else:
            try:
                subscription = _build_subscription_backend(
                    config,
                    sub_cfg.provider,
                    name="subscription",
                    sessions=sessions,
                    task_mode=task_mode,
                )
            except ModelError as e:
                subscription_error = str(e)

            if sub_cfg.backup_provider not in ("none", sub_cfg.provider):
                try:
                    backup_subscription = _build_subscription_backend(
                        config,
                        sub_cfg.backup_provider,
                        name="backup_subscription",
                        sessions=sessions,
                        task_mode=task_mode,
                    )
                except ModelError as e:
                    backup_subscription_error = str(e)

            if subscription is None and backup_subscription is None:
                sessions.close()

    fb = config.models.fallback
    fallback = None
    fb_key = fb.api_key.get_secret_value().strip() if fb.api_key is not None else ""
    if fb_key and fb.model:
        fallback = PricedBackend(
            client=OpenAICompatClient(
                name="fallback",
                base_url=fb.base_url,
                model=fb.model,
                api_key=fb_key,
                timeout=fb.timeout_seconds,
                extra_body=fb.extra_body,
            ),
            price_in=fb.price_input_per_m,
            price_out=fb.price_output_per_m,
            monthly_budget_usd=fb.monthly_budget_usd,
        )

    local_cfg = config.models.local
    local = None
    if local_cfg.enabled and local_cfg.model:
        local = PricedBackend(
            client=OpenAICompatClient(
                name="local", base_url=local_cfg.base_url, model=local_cfg.model, timeout=300.0
            ),
            price_in=0.0,
            price_out=0.0,
        )

    return ModelGateway(
        subscription=subscription,
        subscription_error=subscription_error,
        backup_subscription=backup_subscription,
        backup_subscription_error=backup_subscription_error,
        switch_at_used_percent=sub_cfg.switch_at_used_percent,
        fallback=fallback,
        local=local,
        ledger=UsageLedger(config.data_dir / "usage.jsonl"),
    )


def active_subscription_provider(config: Config, gateway: ModelGateway) -> str:
    """返回当前网关活跃的订阅引擎名（'codex' / 'agy' / 'none'）。"""
    sub = config.models.subscription
    active = gateway.active_subscription()
    if active is not None and active is gateway.backup_subscription:
        return sub.backup_provider
    if active is not None:
        return sub.provider
    if gateway.subscription is None and sub.backup_provider != "none":
        return sub.backup_provider
    return sub.provider


def build_image_backend(
    config: Config,
    provider: str,
    *,
    timeout: float,
) -> SubscriptionBackend:
    """按引擎名构建独立的画图订阅后端（Codex 或 AGY）。"""
    sub = config.models.subscription
    if provider == "agy":
        return AgyBackend.from_agy(
            sub.agy_command,
            config.data_dir / "agy-image",
            app_data_dir=f"{sub.agy_app_data_dir}-image",
            model=sub.agy_model,
            effort="low",
            timeout=timeout,
            instructions=AGY_IMAGE_INSTRUCTIONS,
            settings_profile="image",
            persistent_chats=False,
            enable_native_tools=False,
        )
    return CodexAppServerBackend.from_codex(
        sub.codex_command,
        config.data_dir / "codex-image",
        codex_home=sub.codex_home,
        overrides=talk_only_overrides(image=True),
        model=sub.model,
        effort="low",
        timeout=timeout,
    )


def build_life_backend(
    config: Config,
    provider: str,
    *,
    persona_name: str,
    instructions: str,
    timeout: float,
) -> SubscriptionBackend:
    """按引擎名构建自主活动专用的订阅后端（支持联网与生图）。"""
    sub = config.models.subscription
    if provider == "agy":
        return AgyBackend.from_agy(
            sub.agy_command,
            config.data_dir / "agy-life",
            app_data_dir=f"{sub.agy_app_data_dir}-life",
            model=sub.agy_model,
            effort="low",
            timeout=timeout,
            name="life",
            instructions=AGY_LIFE_INSTRUCTIONS.format(name=persona_name),
            settings_profile="life",
            persistent_chats=False,
            enable_native_tools=False,
        )
    return CodexAppServerBackend.from_codex(
        sub.codex_command,
        config.data_dir / "codex-life",
        codex_home=sub.codex_home,
        overrides=talk_only_overrides(image=True, web=True),
        model=sub.model,
        effort="low",
        timeout=timeout,
        name="life",
        instructions=instructions.format(name=persona_name),
    )


def build_embedder(config: Config) -> OpenAICompatClient:
    emb = config.models.embedding
    return OpenAICompatClient(
        name="embedding", base_url=emb.base_url, model=emb.model, timeout=emb.timeout_seconds
    )
