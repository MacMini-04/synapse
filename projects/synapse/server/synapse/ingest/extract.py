"""Turn an uploaded file of any type into something Claude can read.

Text / code / data formats are read as text. PDFs and images are passed to
Claude as native document / vision content blocks (base64). Office documents
(docx / pptx / xlsx) are extracted to text locally. The result is a list of
Anthropic content blocks ready to drop into a user message.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

TEXT_EXTS = {
    ".md", ".markdown", ".txt", ".text", ".rst", ".org",
    ".csv", ".tsv", ".json", ".yaml", ".yml", ".toml", ".ini", ".xml", ".html", ".htm",
    ".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".go", ".rs", ".rb", ".php",
    ".c", ".h", ".cpp", ".hpp", ".cs", ".sh", ".bash", ".zsh", ".sql", ".css", ".scss",
    ".log", ".env", ".conf", ".gitignore",
}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
IMAGE_MEDIA = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
_MAX_TEXT_CHARS = 200_000

# Extensions extract() can turn into meaningful content blocks.
EXTRACTABLE_EXTS = TEXT_EXTS | IMAGE_EXTS | {".pdf", ".docx", ".pptx", ".xlsx"}


@dataclass
class Extracted:
    filename: str
    kind: str  # text | pdf | image | office | unknown
    blocks: List[dict] = field(default_factory=list)  # Anthropic content blocks
    note: Optional[str] = None  # human-readable note about extraction


def _text_block(text: str) -> dict:
    return {"type": "text", "text": text}


def _read_text(path: Path) -> str:
    raw = path.read_text(encoding="utf-8", errors="replace")
    return raw[:_MAX_TEXT_CHARS]


def _extract_docx(path: Path) -> str:
    from docx import Document

    doc = Document(str(path))
    parts: List[str] = [p.text for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def _extract_pptx(path: Path) -> str:
    from pptx import Presentation

    prs = Presentation(str(path))
    parts: List[str] = []
    for i, slide in enumerate(prs.slides, 1):
        parts.append(f"\n--- Slide {i} ---")
        for shape in slide.shapes:
            if shape.has_text_frame:
                for para in shape.text_frame.paragraphs:
                    line = "".join(run.text for run in para.runs).strip()
                    if line:
                        parts.append(line)
    return "\n".join(parts)


def _extract_xlsx(path: Path) -> str:
    from openpyxl import load_workbook

    wb = load_workbook(str(path), read_only=True, data_only=True)
    parts: List[str] = []
    for ws in wb.worksheets:
        parts.append(f"\n--- Sheet: {ws.title} ---")
        for row in ws.iter_rows(values_only=True):
            cells = ["" if v is None else str(v) for v in row]
            if any(cells):
                parts.append(", ".join(cells))
    wb.close()
    return "\n".join(parts)


def extract(path: str | Path, filename: Optional[str] = None) -> Extracted:
    p = Path(path)
    name = filename or p.name
    ext = Path(name).suffix.lower()

    if ext in TEXT_EXTS or (ext == "" and _looks_textual(p)):
        return Extracted(
            filename=name,
            kind="text",
            blocks=[_text_block(f"File `{name}` contents:\n\n{_read_text(p)}")],
        )

    if ext == ".pdf":
        data = base64.standard_b64encode(p.read_bytes()).decode("ascii")
        return Extracted(
            filename=name,
            kind="pdf",
            blocks=[
                {
                    "type": "document",
                    "source": {"type": "base64", "media_type": "application/pdf", "data": data},
                    "title": name,
                }
            ],
        )

    if ext in IMAGE_EXTS:
        data = base64.standard_b64encode(p.read_bytes()).decode("ascii")
        return Extracted(
            filename=name,
            kind="image",
            blocks=[
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": IMAGE_MEDIA[ext], "data": data},
                }
            ],
        )

    if ext == ".docx":
        return Extracted(name, "office", [_text_block(f"Word document `{name}`:\n\n{_extract_docx(p)}")])
    if ext == ".pptx":
        return Extracted(name, "office", [_text_block(f"Presentation `{name}`:\n\n{_extract_pptx(p)}")])
    if ext == ".xlsx":
        return Extracted(name, "office", [_text_block(f"Spreadsheet `{name}`:\n\n{_extract_xlsx(p)}")])

    # Last resort: try to read as text.
    try:
        return Extracted(
            filename=name,
            kind="text",
            blocks=[_text_block(f"File `{name}` contents:\n\n{_read_text(p)}")],
        )
    except Exception:
        return Extracted(
            filename=name,
            kind="unknown",
            blocks=[_text_block(f"File `{name}` could not be read as text; unsupported type {ext!r}.")],
            note=f"unsupported type {ext!r}",
        )


def _looks_textual(path: Path) -> bool:
    try:
        chunk = path.read_bytes()[:2048]
    except Exception:
        return False
    if b"\x00" in chunk:
        return False
    return True


def has_extractor(path: str | Path) -> bool:
    """True when extract() can produce meaningful content for this file.

    Known text/code/PDF/image/office extensions always qualify; anything else
    qualifies only if the bytes look like text (no NUL byte in the first 2 KB
    — same sniff extract() uses for extensionless files).
    """
    p = Path(path)
    ext = p.suffix.lower()
    if ext in EXTRACTABLE_EXTS:
        return True
    return _looks_textual(p)
