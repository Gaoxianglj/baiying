"""AGY 订阅后端：通过官方 `agy acp`（Agent Client Protocol over stdio）调用 Antigravity 模型。

做法（基于 2026-12-01 阶段 0/2 实测）：
- 使用 `--disable-telemetry --include-default-customizations=false --app-data-dir <相对目录>`：
  隔离在 `~/.gemini/<app_data_dir>/`，不污染主人日常桌面端/CLI 会话与配置，同时复用系统凭据登录态。
- talk 配置写入官方 `permissions.deny` 规则与 `toolPermission="strict"`，禁止内置命令、读写文件与
  URL 访问；若启用原生技能，仅允许 `LocalMcpBridge` 暴露的 `mcp_baiying_*` 白名单工具，其余一切
  `session/request_permission` 一律拒绝。
- image / life 配置保留内置生图子代理或搜索，同时封锁本机命令、写文件、本地 URL 与外部 MCP。
- 聊天按频道保持持久会话（`session/resume`），`policy` 哈希包含 `"agy"`、模型/思考强度与工具表。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import mimetypes
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote
from uuid import uuid4

from companion import __version__
from companion.fs import atomic_write_text
from companion.models.agy_mcp import LocalMcpBridge
from companion.models.codex_app_server import INSTRUCTIONS, render_prompt
from companion.models.openai_compat import ChatMessage, ChatResult, ModelError
from companion.models.runtime import Observer, RunControl, ToolSet
from companion.models.sessions import ChatSessions

log = logging.getLogger(__name__)

AGY_IMAGE_INSTRUCTIONS = (
    "你是一个画师。请调用 image-generator 子代理，按要求画一张图（只画一张）。\n"
    "如果附了图片，那是参考图：按要求参考它的角色、风格或构图。\n"
    "不要执行命令，不要写文件，不要访问网页。生成完成后返回保存的文件路径。"
)

AGY_LIFE_INSTRUCTIONS = """你在陪一个叫“{name}”的 AI 角色度过她的空闲时间：
替她挑事情、查资料、写东西、画画。可以用内置联网搜索与 image-generator 子代理；
不要执行命令，不要写文件。按要求输出；要求 JSON 时只输出 JSON。"""

LOCKDOWN_SETTINGS: dict[str, Any] = {
    "agentMode": "",
    "toolPermission": "strict",
    "enableTerminalSandbox": False,
    "allowNonWorkspaceAccess": False,
    "disableSlashCommands": True,
    "permissions": {
        "deny": [
            "command(*)",
            "read_file(*)",
            "write_file(*)",
            "read_url(*)",
            "execute_url(*)",
            "download_url(*)",
        ]
    },
}

_AUTONOMOUS_SETTINGS: dict[str, Any] = {
    "agentMode": "",
    "toolPermission": "always-proceed",
    "enableTerminalSandbox": False,
    "allowNonWorkspaceAccess": False,
    "disableSlashCommands": True,
    "permissions": {
        "deny": [
            "command(*)",
            "write_file(*)",
            "read_url(*)",
            "execute_url(*)",
            "download_url(*)",
            "mcp(*)",
        ]
    },
}

SETTINGS_PROFILES: dict[str, dict[str, Any]] = {
    "talk": LOCKDOWN_SETTINGS,
    "image": _AUTONOMOUS_SETTINGS,
    "life": _AUTONOMOUS_SETTINGS,
}

_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")
_FILE_URI_RE = re.compile(r"file:///([^\s\)\]>\"'`]+)", re.IGNORECASE)

_RETRYABLE_HINTS = (
    "429",
    "resource_exhausted",
    "rate limit",
    "ratelimit",
    "usage limit",
    "quota",
    "limit reached",
    "too many requests",
    "overloaded",
    "unavailable",
    "timeout",
    "timed out",
    "unauthenticated",
    "not logged in",
    "login required",
    "auth",
    "oauth",
    "额度",
)
_MISSING_SESSION_HINTS = ("not found", "does not exist", "unknown session", "no session")


def validate_app_data_dir(app_data_dir: str) -> str:
    """`agy acp --app-data-dir` 仅接受相对 `~/.gemini` 的安全目录名。"""
    clean = app_data_dir.strip()
    if not clean or clean in {".", ".."}:
        raise ModelError("agy_app_data_dir 不能为空或当前/上级目录")
    p = Path(clean)
    if p.is_absolute() or ":" in clean or clean.startswith(("/", "\\")) or ".." in p.parts:
        raise ModelError(f"agy_app_data_dir 必须为相对目录名，不能是绝对路径：{app_data_dir}")
    return clean


def resolve_agy_command(agy_command: str) -> str:
    """定位 `agy` 可执行文件；Windows 下额外探测默认位置 `%LOCALAPPDATA%\\agy\\bin\\agy.exe`。"""
    candidate = Path(agy_command)
    if candidate.is_file():
        return str(candidate)
    found = shutil.which(agy_command)
    if found:
        return found
    if os.name == "nt" and agy_command.strip().lower() in {"agy", "agy.exe"}:
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        default_exe = local / "agy" / "bin" / "agy.exe"
        if default_exe.is_file():
            return str(default_exe)
    raise ModelError(f"找不到 {agy_command}：请先安装 AGY CLI 并登录 Google 账号")


def ensure_lockdown_settings(
    app_data_dir: str,
    *,
    gemini_home: Path | None = None,
    profile: Literal["talk", "image", "life"] = "talk",
) -> Path:
    """在隔离的 `~/.gemini/<app_data_dir>/settings.json` 写入对应安全配置文件。"""
    clean = validate_app_data_dir(app_data_dir)
    if profile not in SETTINGS_PROFILES:
        raise ModelError(f"未知的 AGY 配置档：{profile}")
    root = (gemini_home or Path.home() / ".gemini") / clean
    path = root / "settings.json"
    data = json.dumps(SETTINGS_PROFILES[profile], indent=2, ensure_ascii=False)
    atomic_write_text(path, data)
    return path


def _is_retryable(text: str) -> bool:
    lower = text.lower()
    return any(h in lower for h in _RETRYABLE_HINTS)


def _decode_file_uri(raw: str) -> Path | None:
    text = unquote(raw).strip()
    if not text:
        return None
    if os.name == "nt" and len(text) >= 2 and text[1] == ":":
        return Path(text)
    if text.startswith("/") and os.name == "nt" and len(text) >= 3 and text[2] == ":":
        return Path(text[1:])
    return Path("/" + text.lstrip("/"))


def _is_generated_image(path: Path, brain_dir: Path) -> bool:
    try:
        resolved = path.resolve()
        rel = resolved.relative_to(brain_dir)
    except (OSError, ValueError):
        return False
    if not resolved.is_file() or resolved.suffix.lower() not in _IMAGE_SUFFIXES:
        return False
    return not any(p in {".user_uploaded", ".system_generated"} for p in rel.parts)


def _allowed_brain_dirs(brain_root: Path, session_id: str) -> list[Path]:
    """仅允许主会话 `brain/<session_id>/` 及本会话登记的 `subagents/*.json` 对应目录。"""
    resolved_root = brain_root.resolve()
    dirs: list[Path] = []
    main_dir = (resolved_root / session_id).resolve()
    if main_dir.is_relative_to(resolved_root) and main_dir.is_dir():
        dirs.append(main_dir)
    sub_meta = main_dir / ".system_generated" / "subagents"
    if sub_meta.is_dir():
        for meta_file in sub_meta.glob("*.json"):
            sub_id = meta_file.stem.strip()
            if not sub_id or "/" in sub_id or "\\" in sub_id or ".." in sub_id:
                continue
            sub_dir = (resolved_root / sub_id).resolve()
            if sub_dir.is_relative_to(resolved_root) and sub_dir.is_dir() and sub_dir not in dirs:
                dirs.append(sub_dir)
    return dirs


def _find_brain_image(brain_root: Path, session_id: str, reply: str) -> Path | None:
    allowed_dirs = _allowed_brain_dirs(brain_root, session_id)
    if not allowed_dirs:
        return None
    for match in _FILE_URI_RE.finditer(reply):
        cand = _decode_file_uri(match.group(1))
        if cand is not None and any(_is_generated_image(cand, d) for d in allowed_dirs):
            return cand.resolve()
    direct = [
        p for d in allowed_dirs for p in d.iterdir() if _is_generated_image(p, d)
    ]
    if direct:
        return max(direct, key=lambda p: p.stat().st_mtime_ns).resolve()
    nested = [
        p for d in allowed_dirs for p in d.rglob("*") if _is_generated_image(p, d)
    ]
    if nested:
        return max(nested, key=lambda p: p.stat().st_mtime_ns).resolve()
    return None


class AgyBackend:
    supports_runtime_hooks = True
    supports_rate_limits = False

    def __init__(
        self,
        *,
        command: list[str],
        workdir: Path,
        app_data_dir: str = "baiying-agy",
        model: str = "gemini-4-hydrogen",
        effort: str = "medium",
        timeout: float = 120.0,
        name: str = "subscription",
        env: dict[str, str] | None = None,
        instructions: str = INSTRUCTIONS,
        sessions: ChatSessions | None = None,
        persistent_chats: bool = True,
        recover_pending: bool = False,
        enable_native_tools: bool = True,
        gemini_home: Path | None = None,
    ) -> None:
        self.name = name
        self.instructions = instructions
        self._env = env
        self.app_data_dir = app_data_dir
        self.model = model
        self.effort = effort
        self.timeout = timeout
        self._command = command
        self._workdir = workdir
        self._gemini_home = gemini_home or (Path.home() / ".gemini")
        self._proc: subprocess.Popen[str] | None = None
        self._inbox: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._stderr: deque[str] = deque(maxlen=30)
        self._stderr_lock = threading.Lock()
        self._next_id = 0
        self._reader: threading.Thread | None = None
        self._stderr_reader: threading.Thread | None = None
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self.last_rate_limits = None
        self.sessions = sessions
        self.persistent_chats = persistent_chats
        self.recover_pending = recover_pending
        self.native_tools_supported = enable_native_tools
        self._mcp: LocalMcpBridge | None = None
        self._loaded: set[str] = set()
        self._observer: Observer | None = None
        self._active_session: str | None = None
        self._control: RunControl | None = None
        self._control_sent: set[str] = set()
        self._interrupt_sent = False

    @classmethod
    def from_agy(
        cls,
        agy_command: str,
        workdir: Path,
        *,
        app_data_dir: str = "baiying-agy",
        model: str = "gemini-4-hydrogen",
        effort: str = "medium",
        settings_profile: Literal["talk", "image", "life"] = "talk",
        gemini_home: Path | None = None,
        env: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> AgyBackend:
        exe = resolve_agy_command(agy_command)
        clean_dir = validate_app_data_dir(app_data_dir)
        workdir.mkdir(parents=True, exist_ok=True)
        ensure_lockdown_settings(clean_dir, gemini_home=gemini_home, profile=settings_profile)
        command = [
            exe,
            "acp",
            "--disable-telemetry",
            "--include-default-customizations=false",
            "--app-data-dir",
            clean_dir,
        ]
        return cls(
            command=command,
            workdir=workdir,
            app_data_dir=clean_dir,
            model=model,
            effort=effort,
            env=env,
            gemini_home=gemini_home,
            **kwargs,
        )

    # ---- 生命周期 ----

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self._loaded.clear()
        self._stderr.clear()
        self._workdir.mkdir(parents=True, exist_ok=True)
        try:
            self._proc = subprocess.Popen(
                self._command,
                cwd=self._workdir,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=self._env,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except OSError as e:
            raise ModelError(f"无法启动 agy acp：{e}", retryable=True) from e
        self._inbox = queue.Queue()
        self._reader = threading.Thread(target=self._read_loop, args=(self._proc,), daemon=True)
        self._stderr_reader = threading.Thread(
            target=self._read_stderr, args=(self._proc,), daemon=True
        )
        self._reader.start()
        self._stderr_reader.start()
        try:
            self._request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "companion", "title": "白璎", "version": __version__},
                },
            )
        except ModelError:
            self.close()
            raise

    def close(self) -> None:
        self._loaded.clear()
        self._active_session = None
        self._control = None
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        for t in (self._reader, self._stderr_reader):
            if t is not None:
                t.join(timeout=5)
        mcp, self._mcp = self._mcp, None
        if mcp is not None:
            mcp.close()

    # ---- 对外接口 ----

    def chat(
        self,
        messages: list[ChatMessage],
        *,
        json_schema: dict[str, Any] | None = None,
        max_tokens: int | None = None,
        session_key: str | None = None,
        session_messages: list[ChatMessage] | None = None,
        session_bootstrap: list[ChatMessage] | None = None,
        tools: ToolSet | None = None,
        observer: Observer | None = None,
        control: RunControl | None = None,
    ) -> ChatResult:
        del max_tokens
        with self._lock:
            self.start()
            started = time.perf_counter()
            has_tools = bool(self.native_tools_supported and tools and tools.specs)
            active_tools = tools if has_tools else None
            instructions = self.instructions
            if active_tools is not None:
                instructions = instructions.replace(
                    "不要执行命令，不要读写文件。",
                    "不要执行命令，也不要自行访问本机。文件与技能操作仅能调用本应用提供的 "
                    "baiying_ 原生工具，由程序检查权限；"
                    "回复中不要输出本地文件路径或 markdown 链接。",
                )
            key = (
                session_key
                if self.sessions is not None and self.persistent_chats and json_schema is None
                else None
            )
            policy = hashlib.sha256(
                (
                    f"agy\n{self.model}\n{self.effort}\n{instructions}\n"
                    f"{self._workdir}\n{self.app_data_dir}\n"
                    + json.dumps(self._command, ensure_ascii=False)
                    + "\n"
                    + json.dumps(
                        active_tools.specs if active_tools is not None else [], sort_keys=True
                    )
                ).encode("utf-8")
            ).hexdigest()

            mcp_servers: list[dict[str, Any]] = []
            if active_tools is not None:
                if self._mcp is None:
                    self._mcp = LocalMcpBridge()
                self._mcp.set_tools(active_tools)
                mcp_servers = [self._mcp.server_config()]
            elif self._mcp is not None:
                self._mcp.set_tools(None)

            row = self.sessions.get(key) if key and self.sessions else None
            if row and (row[1] != policy or (row[2] and not self.recover_pending)):
                self.sessions.retire("policy-change" if row[1] != policy else "uncertain-turn", key)
                row = None
            session_id = row[0] if row else None
            need_configure = False
            try:
                if session_id and session_id not in self._loaded:
                    try:
                        self._request(
                            "session/resume",
                            {
                                "sessionId": session_id,
                                "cwd": str(self._workdir),
                                "mcpServers": mcp_servers,
                            },
                        )
                        need_configure = True
                    except ModelError as e:
                        if not any(s in str(e).lower() for s in _MISSING_SESSION_HINTS):
                            raise
                        assert self.sessions is not None and key is not None
                        self.sessions.retire("missing-thread", key)
                        session_id = None
                        row = None
                if session_id is None:
                    created = self._request(
                        "session/new",
                        {
                            "cwd": str(self._workdir),
                            "mcpServers": mcp_servers,
                            "_meta": {"antigravity": {"systemPrompt": {"append": instructions}}},
                        },
                    )
                    session_id = created.get("sessionId")
                    if not session_id:
                        raise ModelError(f"session/new 返回异常：{str(created)[:200]}")
                    if key and self.sessions is not None:
                        self.sessions.put(key, session_id, policy)
                    need_configure = True
                turn_started = False
                text = ""
                usage: dict[str, Any] = {}
                try:
                    if need_configure:
                        self._apply_session_config(session_id)
                    if key:
                        self._loaded.add(session_id)

                    selected = messages
                    if key and self.sessions is not None:
                        source = session_messages if row else session_bootstrap
                        selected = [
                            m
                            for m in (source if source is not None else messages)
                            if m.event_id is None or self.sessions.unseen(key, m.event_id)
                        ]

                    prompt_text = render_prompt(selected, json_schema)
                    if active_tools is not None:
                        prompt_text += (
                            "\n\n当前已提供对应的原生工具（baiying_*）。需要技能时优先调用原生工具，"
                            "不要把调用写成文本标记；arg 是参数或路径，写文件正文放 content，其他 "
                            "content 填空。屏幕、剪贴板仍按原标记使用。工具返回前不要声称操作完成。"
                        )
                    prompt_blocks: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
                    for m in selected:
                        prompt_blocks.extend(self._image_blocks(m.images))

                    self._observer = observer
                    self._active_session = session_id
                    self._control = control
                    self._control_sent.clear()
                    self._interrupt_sent = False
                    if key and self.sessions is not None:
                        self.sessions.pending(key)
                    turn_started = True
                    self._observe("turn/started", {"threadId": session_id, "turn": {}})
                    text, usage = self._prompt_turn(session_id, prompt_blocks)
                except ModelError as e:
                    if key and turn_started and e.retryable:
                        self.close()
                    raise
                finally:
                    if (
                        key is None
                        and session_id is not None
                        and self._proc is not None
                        and self._proc.poll() is None
                    ):
                        self._close_session_quietly(session_id)
                    self._observer = None
                    self._active_session = None
                    self._control = None
            finally:
                if self._mcp is not None:
                    self._mcp.set_tools(None)

            if key and self.sessions is not None:
                ids = [m.event_id for m in selected if m.event_id]
                self.sessions.complete(key, session_id, ids)

            in_tok = int(usage.get("inputTokens") or 0)
            out_tok = int(usage.get("outputTokens") or 0)
            return ChatResult(
                text=text,
                backend=self.name,
                model=f"{self.model}-{self.effort}" if self.effort else self.model,
                input_tokens=in_tok,
                output_tokens=out_tok,
                seconds=time.perf_counter() - started,
                raw={"session_key": key, "thread_id": session_id} if key else {},
            )

    def generate_image(self, prompt: str, references: Sequence[Path] = ()) -> tuple[Path, str]:
        """用 AGY `image-generator` 子代理生成图片，拷贝进独立工作目录并返回路径与描述。"""
        with self._lock:
            self.start()
            created = self._request(
                "session/new",
                {
                    "cwd": str(self._workdir),
                    "mcpServers": [],
                    "_meta": {"antigravity": {"systemPrompt": {"append": AGY_IMAGE_INSTRUCTIONS}}},
                },
            )
            session_id = created.get("sessionId")
            if not session_id:
                raise ModelError(f"session/new 返回异常：{str(created)[:200]}")
            reply = ""
            try:
                self._apply_session_config(session_id)
                prompt_blocks: list[dict[str, Any]] = [
                    {
                        "type": "text",
                        "text": (
                            "请调用 image-generator 子代理按要求画一张图（只画一张），"
                            f"生成完成后返回保存的文件路径。画面要求：{prompt}"
                        ),
                    },
                    *self._image_blocks(references),
                ]
                reply, _ = self._prompt_turn(session_id, prompt_blocks, allow_empty=True)
                brain_root = (self._gemini_home / self.app_data_dir / "brain").resolve()
                found = _find_brain_image(brain_root, session_id, reply)
                if found is None:
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        time.sleep(0.2)
                        found = _find_brain_image(brain_root, session_id, reply)
                        if found is not None:
                            break
                if found is None:
                    raise ModelError(f"没有画出来：{reply or '没有生成图片'}"[:300])
                self._workdir.mkdir(parents=True, exist_ok=True)
                dest = self._workdir / f"agy-img-{uuid4().hex}{found.suffix.lower()}"
                shutil.copy2(found, dest)
                return dest, prompt
            finally:
                if self._proc is not None and self._proc.poll() is None:
                    self._close_session_quietly(session_id)

    def note_response(self, result: ChatResult, event_id: str) -> None:
        key, sid = result.raw.get("session_key"), result.raw.get("thread_id")
        if self.sessions and key and sid:
            self.sessions.complete(key, sid, [event_id])

    def rotate_sessions(self, reason: str) -> int:
        with self._lock:
            if self.sessions is None:
                return 0
            ids = self.sessions.retire(reason)
            if self._proc is not None and self._proc.poll() is None:
                for sid in ids:
                    if sid in self._loaded:
                        self._close_session_quietly(sid)
            self._loaded.difference_update(ids)
            return len(ids)

    def interrupt_current(self) -> None:
        if self._active_session and not self._interrupt_sent:
            self._interrupt_sent = True
            try:
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/cancel",
                        "params": {"sessionId": self._active_session},
                    }
                )
            except ModelError:
                pass

    def compact_session(self, session_key: str, observer: Observer | None = None) -> bool:
        del session_key, observer
        return False

    def read_rate_limits(self) -> None:
        return None

    # ---- 内部协议处理 ----

    @staticmethod
    def _image_blocks(paths: Sequence[Path]) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        for path in paths:
            mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
            blocks.append(
                {
                    "type": "image",
                    "data": base64.b64encode(path.read_bytes()).decode("ascii"),
                    "mimeType": mime,
                }
            )
        return blocks

    def _apply_session_config(self, session_id: str) -> None:
        applied = False
        if self.model:
            try:
                self._request(
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": "model", "value": self.model},
                )
                applied = True
            except ModelError as e:
                log.debug("session/set_config_option(model) 忽略：%s", e)
        if self.effort:
            try:
                self._request(
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": "thought_level", "value": self.effort},
                )
            except ModelError as e:
                log.debug("session/set_config_option(thought_level) 忽略：%s", e)
        if not applied and self.model:
            model_id = f"{self.model}-{self.effort}" if self.effort else self.model
            try:
                self._request("session/set_model", {"sessionId": session_id, "modelId": model_id})
            except ModelError as e:
                log.debug("session/set_model 忽略：%s", e)

    def _close_session_quietly(self, session_id: str) -> None:
        try:
            self._request(
                "session/close", {"sessionId": session_id}, timeout=min(5.0, self.timeout)
            )
        except ModelError as e:
            log.debug("关闭 AGY 临时会话失败（%s）：%s", session_id, e)

    def _prompt_turn(
        self,
        session_id: str,
        prompt_blocks: list[dict[str, Any]],
        *,
        allow_empty: bool = False,
    ) -> tuple[str, dict[str, Any]]:
        self._next_id += 1
        request_id = self._next_id
        deadline = time.monotonic() + self.timeout
        self._send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "session/prompt",
                "params": {"sessionId": session_id, "prompt": prompt_blocks},
            }
        )
        chunks: list[str] = []
        usage: dict[str, Any] = {}
        while True:
            msg = self._receive(deadline=deadline)
            if msg.get("id") == request_id and "method" not in msg:
                if "error" in msg:
                    err = msg["error"]
                    text = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    raise ModelError(f"AGY 对话失败：{text}", retryable=_is_retryable(text))
                result = msg.get("result") or {}
                if isinstance(result.get("usage"), dict):
                    usage = result["usage"]
                stop_reason = result.get("stopReason")
                if stop_reason == "cancelled":
                    raise ModelError("AGY 本轮已取消", retryable=False)
                if stop_reason not in (None, "end_turn"):
                    raise ModelError(
                        f"AGY 本轮异常结束（{stop_reason}）",
                        retryable=stop_reason in {"max_tokens", "rate_limited", "error"},
                    )
                reply = "".join(chunks).strip()
                if not reply and not allow_empty:
                    raise ModelError("AGY 没有返回任何内容", retryable=True)
                if usage:
                    self._observe(
                        "usage/updated",
                        {
                            "threadId": session_id,
                            "inputTokens": usage.get("inputTokens"),
                            "outputTokens": usage.get("outputTokens"),
                            "cachedReadTokens": usage.get("cachedReadTokens"),
                            "thoughtTokens": usage.get("thoughtTokens"),
                        },
                    )
                return reply, usage

            method = msg.get("method")
            if method == "session/update":
                params = msg.get("params") or {}
                if params.get("sessionId") not in (None, session_id):
                    continue
                upd = params.get("update") or {}
                kind = upd.get("sessionUpdate")
                self._observe("session/update", upd)
                if kind == "agent_message_chunk":
                    content = upd.get("content") or {}
                    if content.get("type") == "text":
                        chunks.append(str(content.get("text", "")))
                elif kind == "usage_update" and isinstance(upd.get("usage"), dict):
                    usage = upd["usage"]
            else:
                self._handle_side_message(msg)

    def _send(self, message: dict[str, Any]) -> None:
        try:
            with self._send_lock:
                proc = self._proc
                if proc is None or proc.stdin is None:
                    raise ModelError("agy acp 进程未启动", retryable=True)
                proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                proc.stdin.flush()
        except (OSError, ValueError) as e:
            raise ModelError(f"agy acp 已退出：{e}", retryable=True) from e

    def _request(
        self, method: str, params: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while True:
            msg = self._receive(deadline=deadline)
            if msg.get("id") == request_id and "method" not in msg:
                if "error" in msg:
                    err = msg["error"]
                    text = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    raise ModelError(f"{method} 失败：{text}", retryable=_is_retryable(text))
                return msg.get("result") or {}
            self._handle_side_message(msg)

    def _handle_side_message(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if "id" not in msg or method is None:
            return
        if method == "session/request_permission":
            params = msg.get("params") or {}
            tc = params.get("toolCall") or {}
            tc_name = str(tc.get("name") or "")
            allowed = self._mcp is not None and tc_name in self._mcp.allowed_acp_tool_names()
            opts = params.get("options") or []
            preferred = "allow_once" if allowed else "reject_once"
            want = "allow" if allowed else "reject"
            opt_id = next(
                (o.get("optionId") for o in opts if str(o.get("kind", "")).lower() == preferred),
                None,
            ) or next(
                (o.get("optionId") for o in opts if want in str(o.get("kind", "")).lower()),
                None,
            )
            outcome = (
                {"outcome": "selected", "optionId": opt_id}
                if opt_id
                else {"outcome": "cancelled"}
            )
            self._send({"jsonrpc": "2.0", "id": msg["id"], "result": {"outcome": outcome}})
            return
        self._send(
            {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "error": {"code": -32601, "message": "本客户端不支持该请求"},
            }
        )

    def _observe(self, method: str, params: dict[str, Any]) -> None:
        if self._observer is not None:
            self._observer(method, params)

    def _pump_control(self) -> None:
        control = self._control
        if control is None or not self._active_session:
            return
        if control.stopped.is_set() or (control.deadline and time.monotonic() > control.deadline):
            self.interrupt_current()
            return
        for item in control.pending():
            if item["id"] in self._control_sent:
                continue
            self._control_sent.add(item["id"])
            control.receipt(
                item["id"],
                False,
                "当前 AGY 后端不支持运行中追加，将在下一轮投递",
            )

    def _receive(self, *, deadline: float | None = None) -> dict[str, Any]:
        limit = time.monotonic() + self.timeout if deadline is None else deadline
        try:
            while True:
                self._pump_control()
                remaining = limit - time.monotonic()
                if remaining <= 0:
                    raise queue.Empty
                try:
                    msg = self._inbox.get(timeout=min(1.0, remaining))
                except queue.Empty:
                    continue
                break
        except queue.Empty as e:
            self.close()
            raise ModelError(f"agy acp {self.timeout:.0f} 秒没有响应", retryable=True) from e
        if msg is None:
            with self._stderr_lock:
                tail = " | ".join(self._stderr)[-200:]
            self.close()
            detail = f"（{tail}）" if tail else ""
            raise ModelError(f"agy acp 意外退出{detail}", retryable=True)
        return msg

    def _read_loop(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        inbox = self._inbox
        try:
            with proc.stdout:
                for line in proc.stdout:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        inbox.put(json.loads(line))
                    except json.JSONDecodeError:
                        log.debug("忽略 agy 非 JSON 输出：%s", line[:200])
        except Exception:
            log.debug("agy stdout 读取线程异常结束", exc_info=True)
        finally:
            inbox.put(None)

    def _read_stderr(self, proc: subprocess.Popen[str]) -> None:
        if proc.stderr is None:
            return
        try:
            with proc.stderr:
                for line in proc.stderr:
                    clean = line.strip()
                    if clean:
                        with self._stderr_lock:
                            self._stderr.append(clean)
        except Exception:
            log.debug("agy stderr 读取线程异常结束", exc_info=True)
