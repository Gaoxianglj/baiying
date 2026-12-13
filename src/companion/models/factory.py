"""按配置组装模型网关与 embedding 客户端。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from companion.config import Config
from companion.models.agy_backend import AgyBackend
from companion.models.codex_app_server import CodexAppServerBackend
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


def build_embedder(config: Config) -> OpenAICompatClient:
    emb = config.models.embedding
    return OpenAICompatClient(
        name="embedding", base_url=emb.base_url, model=emb.model, timeout=emb.timeout_seconds
    )
