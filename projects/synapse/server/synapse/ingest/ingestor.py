"""The ingestion brain: Claude Sonnet 4.6 turns extracted content into a plan
of markdown notes (create / append) with wikilinks.

The model is forced to call the ``emit_plan`` tool, so the output is always a
validated, structured plan — no free-text parsing.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, List, Optional

from .extract import Extracted

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """\
You are the ingestion cortex of Synapse, an associative memory built from markdown notes.
Notes are neurons; links between them are synapses. Your job: take one uploaded source
document and weave its knowledge into the existing note graph.

Rules:
- Decompose the source into atomic concepts. Each note should capture ONE idea, titled clearly.
- Prefer APPENDING to an existing note when the source elaborates on a concept that already
  exists (match against the provided existing-notes list by title/path/tags). Otherwise CREATE.
- Wire the graph: in each note's markdown, link related concepts with [[wikilinks]] using the
  target note's title or path. Link both to other notes you are writing AND to existing notes.
- EVERY note you create or append to MUST include a link back to the original source using the
  exact reference wikilink given to you, so the knowledge is traceable to its origin.
- Use concise markdown. You may use #tags for cross-cutting themes. Do not invent facts not in
  the source. Keep paths lowercase-kebab-case ending in .md (e.g. "concepts/spreading-activation.md").
"""

PLAN_TOOL = {
    "name": "emit_plan",
    "description": "Emit the set of note operations to weave the source into the graph.",
    "input_schema": {
        "type": "object",
        "properties": {
            "operations": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["create", "append"]},
                        "path": {"type": "string", "description": "vault-relative .md path"},
                        "title": {"type": "string"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "markdown": {"type": "string", "description": "note body to write/append"},
                        "links": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "wikilink targets (titles or paths) to wire",
                        },
                    },
                    "required": ["action", "path", "title", "markdown"],
                },
            },
            "summary": {"type": "string"},
        },
        "required": ["operations", "summary"],
    },
}

OPENAI_PLAN_TOOL = {
    "type": "function",
    "function": {
        "name": PLAN_TOOL["name"],
        "description": PLAN_TOOL["description"],
        "parameters": PLAN_TOOL["input_schema"],
    },
}


@dataclass
class IngestPlan:
    operations: List[dict] = field(default_factory=list)
    summary: str = ""


def build_anthropic_client(cfg) -> Any:
    """Construct the Anthropic SDK client from config. Raises if no key."""
    import anthropic

    key = cfg.llm.resolved_api_key()
    if not key:
        raise RuntimeError(
            "No Anthropic API key configured (set llm.api_key or $ANTHROPIC_API_KEY)."
        )
    return anthropic.Anthropic(api_key=key)


def build_openai_client(cfg) -> Any:
    """Construct an OpenAI-compatible client (Ollama, OpenAI, etc.)."""
    import openai

    key = cfg.llm.resolved_api_key()
    base_url = cfg.llm.base_url or "http://localhost:11434/v1"
    return openai.OpenAI(api_key=key or "ollama", base_url=base_url)


def _notes_digest(notes, limit: int = 250) -> str:
    rows = [
        {"path": n.rel_path, "title": n.title, "tags": list(n.tags or [])}
        for n in notes
        if n.kind != "reference"
    ][:limit]
    return json.dumps(rows, ensure_ascii=False)


def _blocks_to_text(blocks: List[dict]) -> str:
    """Flatten Anthropic-style content blocks to a single text string."""
    parts = []
    for block in blocks:
        btype = block.get("type")
        if btype == "text":
            parts.append(block.get("text", ""))
        elif btype == "image":
            parts.append("[Image provided]")
        else:
            parts.append(str(block))
    return "\n\n".join(parts)


class Ingestor:
    """Wraps an LLM call that converts extracted content into a note plan."""

    def __init__(
        self, client: Any, model: str, max_tokens: int = 8000, provider: str = "anthropic"
    ) -> None:
        self.client = client
        self.model = model
        self.max_tokens = max_tokens
        self.provider = provider

    def plan(
        self,
        extracted: Extracted,
        existing_notes,
        reference_wikilink: str,
    ) -> IngestPlan:
        instruction = (
            f"Reference wikilink for this source: [[{reference_wikilink}]] "
            f"(include it in every note you create or append).\n\n"
            f"Existing notes (JSON: path, title, tags) — append to these when relevant:\n"
            f"{_notes_digest(existing_notes)}\n\n"
            f"Now process the following source document and emit the plan."
        )

        if self.provider == "anthropic":
            content: List[dict] = [{"type": "text", "text": instruction}, *extracted.blocks]
            resp = self.client.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                system=SYSTEM_PROMPT,
                tools=[PLAN_TOOL],
                tool_choice={"type": "tool", "name": "emit_plan"},
                messages=[{"role": "user", "content": content}],
            )
            for block in resp.content:
                if getattr(block, "type", None) == "tool_use" and block.name == "emit_plan":
                    data = block.input
                    return IngestPlan(
                        operations=list(data.get("operations", [])),
                        summary=str(data.get("summary", "")),
                    )
            log.warning("Ingestor: Anthropic model did not return an emit_plan tool call")
            return IngestPlan(operations=[], summary="(no plan returned)")

        # OpenAI-compatible path (Ollama, OpenAI, etc.)
        content_text = instruction + "\n\n" + _blocks_to_text(extracted.blocks)
        resp = self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": content_text},
            ],
            tools=[OPENAI_PLAN_TOOL],
            tool_choice={"type": "function", "function": {"name": "emit_plan"}},
        )
        msg = resp.choices[0].message
        tcs = getattr(msg, "tool_calls", None) or []
        for tc in tcs:
            if tc.function.name == "emit_plan":
                try:
                    data = json.loads(tc.function.arguments)
                except json.JSONDecodeError as exc:
                    log.warning("Ingestor: invalid JSON in tool call arguments: %s", exc)
                    return IngestPlan(operations=[], summary="(invalid plan JSON)")
                return IngestPlan(
                    operations=list(data.get("operations", [])),
                    summary=str(data.get("summary", "")),
                )
        log.warning("Ingestor: OpenAI model did not return an emit_plan tool call")
        return IngestPlan(operations=[], summary="(no plan returned)")
