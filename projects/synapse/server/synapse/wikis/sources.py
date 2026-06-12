"""Pure helpers for source-mode sync: deterministic ref ids, path slugging,
exclusion logic, and gitignore parsing (spec §5.1).

Nothing in this module touches the database or the filesystem — it is safe to
import anywhere and trivial to unit-test.
"""

from __future__ import annotations

import hashlib
import re
from fnmatch import fnmatch
from pathlib import Path
from typing import List, Optional

# Dirs/files always skipped regardless of user config.
DEFAULT_EXCLUDES = {
    ".git", ".svn", ".hg", "node_modules", "__pycache__", ".pytest_cache",
    ".venv", "venv", "dist", "build", ".idea", ".vscode", ".DS_Store",
}

_HIDDEN_RE = re.compile(r"(^|/)\.[^/]+")


def ref_id_for(wiki_id: str, rel_path: str) -> str:
    """Deterministic 12-char ref id for a (wiki, path) pair."""
    return hashlib.sha1(f"ref:{wiki_id}:{rel_path}".encode("utf-8")).hexdigest()[:12]


def file_note_path(rel_path: str) -> str:
    """Vault-relative path for the file note derived from a source file.

    Slugifies every path part: ``src/Main.PY`` → ``files/src/main-py.md``.
    """
    parts = Path(rel_path).parts
    slugged = [re.sub(r"[^a-z0-9]+", "-", p.lower()).strip("-") or "file" for p in parts]
    return "files/" + "/".join(slugged) + ".md"


def parse_gitignore(text: str) -> List[str]:
    """Return the non-negated glob patterns from a ``.gitignore`` string.

    Empty lines, comments, and ``!``-negation lines are dropped. Trailing
    slashes are stripped so the pattern works as both a dir and a prefix match.
    """
    patterns: List[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        patterns.append(line.strip("/"))
    return patterns


def is_excluded(
    rel_path: str,
    *,
    exclude: Optional[List[str]] = None,
    gitignore: Optional[List[str]] = None,
    include: Optional[List[str]] = None,
) -> bool:
    """Whether a source-relative path should be skipped during reconcile.

    Exclusion order:
    1. Hidden files/dirs (``.git``, ``.github/...``, ``src/.hidden.py``).
    2. Default blocked directories (``node_modules``, ``__pycache__``, ...).
    3. Explicit ``exclude`` globs / ``gitignore`` patterns.
    4. If ``include`` is non-empty, the path must match at least one pattern.
    """
    # 1. hidden / 2. default excludes
    if _HIDDEN_RE.search(rel_path):
        return True
    parts = Path(rel_path).parts
    if any(p in DEFAULT_EXCLUDES for p in parts):
        return True

    # 3. explicit globs
    for pat in (exclude or []) + (gitignore or []):
        # Full-path match or any part match
        if fnmatch(rel_path, pat) or any(fnmatch(p, pat) for p in parts):
            return True

    # 4. include filter
    if include:
        return not any(fnmatch(rel_path, pat) for pat in include)

    return False
