"""Markdown 二级标题小节提取与列表渲染公共工具。"""

from __future__ import annotations


def extract_section_lines(
    markdown: str,
    heading_keyword: str = "",
    *,
    exact_title: str | None = None,
) -> list[str]:
    """提取 Markdown 中匹配的 `## ...` 二级标题下的原始正文行。"""
    lines = markdown.splitlines()
    for i, line in enumerate(lines):
        matched = (
            line.strip() == exact_title
            if exact_title is not None
            else (line.startswith("## ") and heading_keyword in line)
        )
        if not matched:
            continue
        body: list[str] = []
        for nxt in lines[i + 1 :]:
            if nxt.startswith("## "):
                break
            body.append(nxt)
        return body
    return []


def extract_section(
    markdown: str,
    heading_keyword: str = "",
    *,
    exact_title: str | None = None,
) -> str:
    """提取 Markdown 中匹配的 `## ...` 二级标题下的正文文本（去除首尾空白）。"""
    return "\n".join(
        extract_section_lines(markdown, heading_keyword, exact_title=exact_title)
    ).strip()


def parse_markdown_sections(text: str) -> dict[str, list[str]]:
    """提取 Markdown 二级标题下的无序列表条目（不含前导 '- '）。"""
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("## "):
            current = line[3:].strip()
            sections.setdefault(current, [])
        elif current is not None and line.startswith("- "):
            item = line[2:].strip()
            if item:
                sections[current].append(item)
    return sections


def render_markdown_sections(sections: dict[str, list[str]]) -> str:
    """把 `{标题: [条目...]}` 渲染为标准二级标题列表 Markdown。"""
    parts = []
    for name, lines in sections.items():
        body = "\n".join(f"- {line}" for line in lines)
        parts.append(f"## {name}\n\n{body}" if body else f"## {name}")
    return "\n\n".join(parts)
