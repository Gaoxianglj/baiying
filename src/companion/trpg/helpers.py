"""TRPG 模块共享的轻量解析与规则辅助工具（消除跨文件重复实现）。"""

from __future__ import annotations

import json
import re
from typing import Any

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)

COC_SKILL_ALIASES: dict[str, str] = {
    "力量": "STR",
    "体质": "CON",
    "体型": "SIZ",
    "敏捷": "DEX",
    "外貌": "APP",
    "智力": "INT",
    "灵感": "INT",
    "意志": "POW",
    "教育": "EDU",
    "幸运": "LUCK",
    "理智": "SAN",
}


def parse_json_object(raw: str) -> dict[str, Any]:
    """解析模型返回的 JSON 对象，兼容 Markdown 代码块包裹与前后噪声。"""
    text = raw.strip()
    if text.startswith("```"):
        match = _FENCE_RE.search(text)
        if match:
            text = match.group(1).strip()
        else:
            text = text.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("返回的 JSON 不是对象")
    return data
