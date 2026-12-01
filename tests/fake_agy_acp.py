"""模拟 `agy acp` 的 JSON-RPC 2.0 行为，供单元测试使用。"""

from __future__ import annotations

import json
import os
import select
import sys
import threading
import time
from pathlib import Path
from uuid import uuid4

sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")

reply = os.environ.get("FAKE_AGY_REPLY", "你好呀，我在")
replies = json.loads(os.environ.get("FAKE_AGY_REPLIES", "[]"))
fail = os.environ.get("FAKE_AGY_FAIL", "")
req_perm = os.environ.get("FAKE_AGY_REQUEST_PERMISSION", "") == "1"
no_cfg_opt = os.environ.get("FAKE_AGY_NO_CONFIG_OPTION", "") == "1"
slow_ms = int(os.environ.get("FAKE_AGY_SLOW_MS", "0"))
state_path = os.environ.get("FAKE_AGY_STATE_PATH")
log_path = os.environ.get("FAKE_AGY_LOG")

state = (
    json.loads(Path(state_path).read_text("utf-8"))
    if state_path and Path(state_path).exists()
    else {}
)
turns = 0


def send(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def record(msg: dict) -> None:
    if log_path:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(msg, ensure_ascii=False) + "\n")


def read() -> dict | None:
    line = sys.stdin.readline()
    if not line:
        return None
    msg = json.loads(line)
    record(msg)
    return msg


def save_state() -> None:
    if state_path:
        Path(state_path).write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


cancel_event = threading.Event()


def main() -> None:
    global turns
    while True:
        msg = read()
        if msg is None:
            break
        method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if method == "initialize":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "protocolVersion": 1,
                        "agentCapabilities": {
                            "loadSession": True,
                            "promptCapabilities": {"image": True},
                        },
                        "agentInfo": {"name": "Fake Antigravity ACP", "version": "1.5.9"},
                    },
                }
            )
        elif method == "session/new":
            assert params.get("mcpServers") == []
            sp = ((params.get("_meta") or {}).get("antigravity") or {}).get("systemPrompt") or {}
            assert "对话代理" in sp.get("append", "")
            sid = uuid4().hex
            state[sid] = []
            save_state()
            send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid}})
        elif method == "session/resume":
            sid = params["sessionId"]
            if sid in state:
                send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid}})
            else:
                err = {"code": -32004, "message": "session not found"}
                send({"jsonrpc": "2.0", "id": rid, "error": err})
        elif method == "session/set_config_option":
            if no_cfg_opt:
                err = {"code": -32601, "message": "unknown method"}
                send({"jsonrpc": "2.0", "id": rid, "error": err})
            else:
                send({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": []}})
        elif method == "session/set_model":
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif method == "session/close":
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif method == "session/cancel":
            cancel_event.set()
        elif method == "session/prompt":
            sid = params["sessionId"]
            prompt = params["prompt"]
            text = prompt[0]["text"]
            state.setdefault(sid, []).append(text)
            save_state()

            if req_perm:
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": 900,
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": sid,
                            "toolCall": {"name": "read_file"},
                            "options": [
                                {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                                {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
                            ],
                        },
                    }
                )
                ans = read()
                assert ans and ans.get("id") == 900
                assert ans["result"]["outcome"] == {"outcome": "selected", "optionId": "deny"}

            if fail == "rate_limit":
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "error": {"code": 429, "message": "RESOURCE_EXHAUSTED: rate limit reached"},
                    }
                )
                continue
            if fail == "auth":
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "error": {"code": 401, "message": "unauthenticated: login required"},
                    }
                )
                continue

            if slow_ms > 0:
                deadline = time.monotonic() + slow_ms / 1000.0
                cancelled = False
                while time.monotonic() < deadline:
                    # cancel 由后台 _stdin_pump 线程注入 cancel_event
                    time.sleep(0.05)
                if cancel_event.is_set():
                    cancelled = True
                if cancelled:
                    send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}})
                    continue

            images = [b for b in prompt if b.get("type") == "image"]
            if images:
                out = f"我看到了 {len(images)} 张图"
            elif "JSON Schema" in text:
                out = '{"ok": true}'
            else:
                out = replies[min(turns, len(replies) - 1)] if replies else reply
            turns += 1

            half = len(out) // 2
            for piece in (out[:half], out[half:]):
                if piece:
                    send(
                        {
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": sid,
                                "update": {
                                    "sessionUpdate": "agent_message_chunk",
                                    "content": {"type": "text", "text": piece},
                                },
                            },
                        }
                    )
            send(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "stopReason": "end_turn",
                        "usage": {
                            "inputTokens": 120,
                            "outputTokens": 24,
                            "cachedReadTokens": 80,
                            "thoughtTokens": 10,
                        },
                    },
                }
            )
        elif rid is not None:
            err = {"code": -32601, "message": f"unknown {method}"}
            send({"jsonrpc": "2.0", "id": rid, "error": err})


if slow_ms > 0:
    # 用后台线程收 stdin，确保慢响应期间也能立即收到 session/cancel
    import queue

    _q: queue.Queue[dict | None] = queue.Queue()

    def _stdin_pump() -> None:
        while True:
            line = sys.stdin.readline()
            if not line:
                _q.put(None)
                break
            m = json.loads(line)
            record(m)
            if m.get("method") == "session/cancel":
                cancel_event.set()
            else:
                _q.put(m)

    threading.Thread(target=_stdin_pump, daemon=True).start()
    read = _q.get  # type: ignore[assignment]

del select
main()
