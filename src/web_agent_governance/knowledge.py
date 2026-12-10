"""单条人工工程知识：精确内容hash，运行snapshot独占创建。"""

import hashlib
from pathlib import Path
from typing import Any

from web_agent_governance.contracts import (
    ExposureRecord,
    KnowledgeSelection,
    KnowledgeVersion,
    MatchLocation,
)


def load_knowledge(path: Path) -> KnowledgeVersion:
    return KnowledgeVersion.model_validate_json(path.read_bytes())


def render_knowledge(knowledge: KnowledgeVersion) -> str:
    return (
        f"<wkg-knowledge id={knowledge.oku_id} version={knowledge.version} "
        f"sha256={knowledge.content_sha256}>\n{knowledge.content}\n</wkg-knowledge>"
    )


def detect_exposure(
    body: dict[str, Any],
    knowledge: KnowledgeVersion | None,
    selection: KnowledgeSelection,
    source: dict[str, Any] | None,
) -> ExposureRecord:
    block = render_knowledge(knowledge) if knowledge else None
    matches: list[MatchLocation] = []
    messages = body.get("messages", [])
    for mi, message in enumerate(messages):
        parts = message.get("content", [])
        parts = [{"text": parts}] if isinstance(parts, str) else parts
        for pi, part in enumerate(parts):
            text = part.get("text", "")
            start = 0
            while block and (offset := text.find(block, start)) >= 0:
                matches.append(
                    MatchLocation(
                        message_index=mi,
                        text_part_index=pi,
                        byte_offset=len(text[:offset].encode()),
                        byte_length=len(block.encode()),
                    )
                )
                start = offset + len(block)
    fields: dict[str, Any] = dict(
        selection=selection,
        content_matches=matches,
        content_hash=knowledge.content_sha256 if knowledge else None,
        block_hash=hashlib.sha256(block.encode()).hexdigest() if block else None,
    )
    if source is None:
        return ExposureRecord(**fields, reason="source_context_unavailable")
    try:
        mi, pi = source["message_index"], source["text_part_index"]
        if mi != next(i for i, m in enumerate(messages) if m.get("role") == "user"):
            raise ValueError("Not the native first user prompt")
        content = messages[mi]["content"]
        if not isinstance(content, list) or content[0] != source["prefix"]:
            raise ValueError("Merged or changed instructions")
        if content[1:pi] != source["goal_parts"]:
            raise ValueError("Changed goal parts")
        text = content[pi]["text"]
        if content[pi].get("type") != "text":
            raise ValueError("Non-text source")
    except (KeyError, IndexError, TypeError, ValueError, StopIteration):
        return ExposureRecord(**fields, reason="source_structure_ambiguous")
    locations = [m for m in matches if m.message_index == mi and m.text_part_index == pi]
    if block and text == "\n\n## Extra instructions:\n\n" + block + "\n":
        return ExposureRecord(
            **fields,
            locations=locations,
            prepared_presence="full",
            exposed=True,
            reason="exact_native_extra_instructions"
            if selection.injected
            else "unexpected_injection",
        )
    if not selection.injected:
        return ExposureRecord(
            **fields,
            prepared_presence="absent",
            exposed=False,
            reason="native_extra_instructions_disabled",
        )
    if block and ("<wkg-knowledge" in text or block in text):
        return ExposureRecord(
            **fields, prepared_presence="partial", exposed=False, reason="native_block_incomplete"
        )
    return ExposureRecord(
        **fields, prepared_presence="absent", exposed=False, reason="native_block_absent"
    )
