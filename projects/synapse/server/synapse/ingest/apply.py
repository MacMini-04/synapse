"""Apply an ingestion plan to the vault: write/merge markdown, then index.

The LLM only decides *what* markdown to write and *which* links to wire; this
module writes the files and the indexer turns them into the synaptic graph.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

import yaml

from .ingestor import IngestPlan

log = logging.getLogger(__name__)


@dataclass
class ApplyResult:
    created: List[str] = field(default_factory=list)
    appended: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)


def _safe_abs(path: str, vault_root: Path) -> Path:
    rel = (path or "untitled").strip().lstrip("/")
    if not rel.endswith(".md"):
        rel += ".md"
    abs_path = (vault_root / rel).resolve()
    abs_path.relative_to(vault_root)  # raises ValueError if it escapes
    return abs_path


def _frontmatter(title: str, tags: List[str], source: str) -> str:
    meta = {"title": title, "tags": list(tags or []), "source": source, "kind": "note"}
    return "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True) + "---\n\n"


def _ensure_backlink(markdown: str, reference_wikilink: str) -> str:
    token = f"[[{reference_wikilink}]]"
    if token in markdown:
        return markdown
    return markdown.rstrip() + f"\n\nSource: {token}\n"


def apply_plan(
    plan: IngestPlan,
    indexer,
    vault_root: str | Path,
    reference_wikilink: str,
) -> ApplyResult:
    root = Path(vault_root).expanduser().resolve()
    result = ApplyResult()
    touched: List[Path] = []

    for op in plan.operations:
        try:
            abs_path = _safe_abs(str(op.get("path", "")), root)
        except ValueError:
            result.errors.append(f"path escapes vault: {op.get('path')!r}")
            continue

        body = _ensure_backlink(str(op.get("markdown", "")), reference_wikilink)
        title = str(op.get("title") or abs_path.stem)
        tags = [str(t) for t in (op.get("tags") or [])]
        action = op.get("action", "create")
        exists = abs_path.exists()

        abs_path.parent.mkdir(parents=True, exist_ok=True)
        if action == "append" and exists:
            current = abs_path.read_text(encoding="utf-8")
            abs_path.write_text(current.rstrip() + "\n\n" + body + "\n", encoding="utf-8")
            result.appended.append(str(abs_path.relative_to(root)))
        elif exists:
            current = abs_path.read_text(encoding="utf-8")
            abs_path.write_text(current.rstrip() + "\n\n" + body + "\n", encoding="utf-8")
            result.appended.append(str(abs_path.relative_to(root)))
        else:
            abs_path.write_text(_frontmatter(title, tags, reference_wikilink) + body + "\n", encoding="utf-8")
            result.created.append(str(abs_path.relative_to(root)))

        touched.append(abs_path)

    for p in touched:
        try:
            indexer.index_file(p)
        except Exception as exc:  # noqa: BLE001
            result.errors.append(f"index {p.name}: {exc}")

    indexer.rebuild_edges()
    return result
