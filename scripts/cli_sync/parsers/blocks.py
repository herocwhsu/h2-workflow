"""Text from Anthropic/OpenAI-style content blocks, shared by the Claude and Codex parsers."""

from __future__ import annotations


from typing import Any


def _extract_text_from_blocks(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content) if content is not None else ""
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict):
            btype = block.get("type")
            if btype in ("text", "input_text", "output_text") and block.get("text"):
                parts.append(str(block["text"]))
    return "\n".join(parts).strip()
