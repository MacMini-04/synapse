"""Markdown parser: extracts title, tags, wikilinks/links, and body."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

import frontmatter

_TAG_RE = re.compile(r"(?:(?<=^)|(?<=\s))#([A-Za-z0-9_\-/]+)")
_WIKILINK_RE = re.compile(r"\[\[([^\[\]|]+?)(?:\|[^\[\]]+)?\]\]")
_MDLINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+\.md)(?:#[^)]*)?\)")
_H1_RE = re.compile(r"^\s*#\s+(.+?)\s*$", re.MULTILINE)
_FENCE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")


@dataclass
class ParsedNote:
    title: str
    tags: List[str] = field(default_factory=list)
    links: List[str] = field(default_factory=list)
    body: str = ""
    frontmatter: dict = field(default_factory=dict)


def _normalize_tag(t: str) -> str:
    return t.strip().lstrip("#")


def _extract_inline_tags(body: str) -> List[str]:
    cleaned = _FENCE_RE.sub("", body)
    cleaned = _INLINE_CODE_RE.sub("", cleaned)
    return [m.group(1) for m in _TAG_RE.finditer(cleaned)]


def _extract_links(body: str) -> List[str]:
    cleaned = _FENCE_RE.sub("", body)
    cleaned = _INLINE_CODE_RE.sub("", cleaned)
    links: List[str] = []
    for m in _WIKILINK_RE.finditer(cleaned):
        links.append(m.group(1).strip())
    for m in _MDLINK_RE.finditer(cleaned):
        links.append(m.group(2).strip())
    return links


def parse_markdown(text: str, fallback_title: Optional[str] = None) -> ParsedNote:
    post = frontmatter.loads(text)
    fm = dict(post.metadata or {})
    body = post.content or ""

    title: Optional[str] = None
    fm_title = fm.get("title")
    if isinstance(fm_title, str) and fm_title.strip():
        title = fm_title.strip()
    if title is None:
        h1 = _H1_RE.search(body)
        if h1:
            title = h1.group(1).strip()
    if title is None:
        title = (fallback_title or "untitled").strip()

    tags: List[str] = []
    seen: set[str] = set()
    fm_tags = fm.get("tags")
    if isinstance(fm_tags, list):
        for t in fm_tags:
            if t is None:
                continue
            nt = _normalize_tag(str(t))
            if nt and nt not in seen:
                seen.add(nt)
                tags.append(nt)
    elif isinstance(fm_tags, str):
        for piece in re.split(r"[,\s]+", fm_tags):
            nt = _normalize_tag(piece)
            if nt and nt not in seen:
                seen.add(nt)
                tags.append(nt)

    for nt in _extract_inline_tags(body):
        nt = _normalize_tag(nt)
        if nt and nt not in seen:
            seen.add(nt)
            tags.append(nt)

    links: List[str] = []
    link_seen: set[str] = set()
    for link in _extract_links(body):
        if link not in link_seen:
            link_seen.add(link)
            links.append(link)

    return ParsedNote(title=title, tags=tags, links=links, body=body, frontmatter=fm)


def parse_file(path: str | Path) -> ParsedNote:
    p = Path(path)
    text = p.read_text(encoding="utf-8")
    return parse_markdown(text, fallback_title=p.stem)
