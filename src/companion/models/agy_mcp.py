"""面向 `agy acp` 的进程内受控本地 HTTP MCP 桥接层。

仅在本地回环地址（127.0.0.1 随机端口）监听，强制校验每轮随机生成的 Bearer Token，
把白璎现有 `ToolSet`（`NativeSkills`）暴露给受控的 `agy acp` 会话。
"""

from __future__ import annotations

import http.server
import json
import logging
import secrets
import threading
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from companion import __version__
from companion.models.runtime import ToolSet

log = logging.getLogger(__name__)


def _to_mcp_content(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    content: list[dict[str, Any]] = []
    for item in items:
        kind = item.get("type")
        if kind == "inputText":
            content.append({"type": "text", "text": str(item.get("text", ""))})
        elif kind == "inputImage":
            url = str(item.get("imageUrl") or "")
            if url.startswith("data:") and ";base64," in url:
                header, b64 = url.split(";base64,", 1)
                mime = header.removeprefix("data:") or "image/jpeg"
                content.append({"type": "image", "data": b64, "mimeType": mime})
    return content or [{"type": "text", "text": ""}]


class LocalMcpBridge:
    """进程内 Streamable HTTP MCP 服务端，仅向当前活跃会话暴露白名单技能。"""

    def __init__(self, *, server_name: str = "baiying") -> None:
        self.server_name = server_name
        self.token = secrets.token_hex(24)
        self._lock = threading.Lock()
        self._call_lock = threading.Lock()
        self._tools: ToolSet | None = None
        bridge = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

            def _drain_small_body(self) -> None:
                try:
                    n = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    return
                if 0 < n <= 65536:
                    self.rfile.read(n)

            def do_POST(self) -> None:  # noqa: N802
                if urlparse(self.path).path != "/mcp":
                    self._drain_small_body()
                    self._send_empty(404)
                    return
                auth = self.headers.get("Authorization", "")
                expected = f"Bearer {bridge.token}"
                if not secrets.compare_digest(auth, expected):
                    self._drain_small_body()
                    self._send_empty(401)
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    self._send_empty(400)
                    return
                if length < 0 or length > 10 * 1024 * 1024:
                    self._send_empty(413 if length > 0 else 400)
                    return
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._send_json(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32700, "message": "Parse error"},
                        },
                    )
                    return
                if not isinstance(body, dict):
                    self._send_empty(400)
                    return
                if body.get("id") is None:
                    self._send_empty(202)
                    return
                resp = bridge._dispatch(body)
                self._send_json(200, resp)

            def _send_empty(self, status: int) -> None:
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(encoded)

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def set_tools(self, tools: ToolSet | None) -> None:
        with self._lock:
            self._tools = tools

    def allowed_acp_tool_names(self) -> set[str]:
        with self._lock:
            tools = self._tools
            if tools is None:
                return set()
            return {
                f"mcp_{self.server_name}_{spec['name']}"
                for spec in tools.specs
                if isinstance(spec.get("name"), str)
            }

    def server_config(self) -> dict[str, Any]:
        return {
            "type": "http",
            "name": self.server_name,
            "url": f"http://127.0.0.1:{self.port}/mcp",
            "headers": [{"name": "Authorization", "value": f"Bearer {self.token}"}],
        }

    def close(self) -> None:
        with self._lock:
            self._tools = None
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def _dispatch(self, body: dict[str, Any]) -> dict[str, Any]:
        rid = body.get("id")
        method = body.get("method")
        params = body.get("params") or {}
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": self.server_name, "version": __version__},
                },
            }
        if method == "tools/list":
            with self._lock:
                specs = list(self._tools.specs) if self._tools is not None else []
            mcp_tools = [
                {
                    "name": s["name"],
                    "description": s.get("description", ""),
                    "inputSchema": s.get("inputSchema") or {"type": "object", "properties": {}},
                }
                for s in specs
            ]
            return {"jsonrpc": "2.0", "id": rid, "result": {"tools": mcp_tools}}
        if method == "tools/call":
            return self._handle_tool_call(rid, params)
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def _handle_tool_call(self, rid: Any, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            tools = self._tools
        if tools is None:
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "content": [{"type": "text", "text": "当前没有可用技能，拒绝执行。"}],
                    "isError": True,
                },
            }
        name = str(params.get("name") or "")
        allowed = {s.get("name") for s in tools.specs}
        if name not in allowed:
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "content": [{"type": "text", "text": f"未知或未授权的工具：{name}"}],
                    "isError": True,
                },
            }
        args = params.get("arguments")
        meta = params.get("_meta") or {}
        progress_token = meta.get("progressToken")
        raw_id = (
            progress_token
            if progress_token is not None
            else (rid if rid is not None else uuid4().hex)
        )
        call_id = str(raw_id)
        try:
            with self._call_lock:
                outcome = tools.call(name, args if isinstance(args, dict) else {}, call_id)
        except Exception:
            log.exception("本地 MCP 技能调用失败：%s", name)
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "content": [{"type": "text", "text": "工具调用失败，请核对实际状态。"}],
                    "isError": True,
                },
            }
        items = outcome.get("contentItems") or []
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "content": _to_mcp_content(items),
                "isError": not bool(outcome.get("success", True)),
            },
        }
