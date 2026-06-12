"""Pydantic request/response models for the REST API."""

from __future__ import annotations

from typing import Dict, List, Optional

from pydantic import BaseModel, Field


class StatsResponse(BaseModel):
    notes: int
    references: int
    synapses: int
    recalls: int


class GraphNode(BaseModel):
    id: str
    label: str
    kind: str = "note"
    degree: int = 0
    tags: List[str] = Field(default_factory=list)
    # Set only in the merged ``?wiki=__all__`` view, where ``id`` is
    # ``"{wiki}:{note_id}"`` to keep ids unique across clusters.
    wiki: Optional[str] = None
    note_id: Optional[str] = None
    # Populated for reference nodes when the original file is an image.
    source_ref: Optional[str] = None
    image_url: Optional[str] = None


class GraphEdge(BaseModel):
    source: str
    target: str
    weight: float = 1.0
    type: str = "link"


class GraphResponse(BaseModel):
    nodes: List[GraphNode]
    edges: List[GraphEdge]


class NoteSummary(BaseModel):
    id: str
    title: Optional[str] = None
    path: str
    kind: str = "note"
    tags: List[str] = Field(default_factory=list)
    degree: int = 0


class NoteNeighbor(BaseModel):
    source: str
    target: str
    weight: float
    type: str


class NoteResponse(BaseModel):
    id: str
    path: str
    title: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    kind: str = "note"
    source_ref: Optional[str] = None
    content: str = ""
    neighbors: List[NoteNeighbor] = Field(default_factory=list)


class NoteUpdateRequest(BaseModel):
    content: str


class NoteCreateRequest(BaseModel):
    path: str
    content: str


class RecallRequest(BaseModel):
    query: str
    max_nodes: Optional[int] = None
    max_tokens: Optional[int] = None
    recency_boost: bool = True  # boost recently created notes in seed selection
    scope: str = "auto"  # "auto" (local-first) | "local" | "all" (constellation)


class RecallNodeModel(BaseModel):
    id: str
    title: Optional[str] = None
    path: Optional[str] = None
    kind: str = "note"
    activation: float
    step: int
    snippet: str
    # [{ref_id, original_name, source_path, download_url, reference_note}]
    sources: List[dict] = Field(default_factory=list)


class RecallResponse(BaseModel):
    query_id: str
    nodes: List[RecallNodeModel]
    markdown: str
    trace: List[Dict[str, float]] = Field(default_factory=list)
    seeds: Dict[str, float] = Field(default_factory=dict)
    steps_used: int = 0
    hebbian_updates: int = 0
    scope: str = "local"  # "local" | "constellation"


class FiringRow(BaseModel):
    note_id: str
    activation: float
    step: int


class RecallDetail(BaseModel):
    id: str
    text: str
    outcome: Optional[str] = None
    created_at: float
    firing: List[FiringRow] = Field(default_factory=list)


class RecallHistoryItem(BaseModel):
    id: str
    text: str
    outcome: Optional[str] = None
    created_at: float


class RecallHistoryResponse(BaseModel):
    recalls: List[RecallHistoryItem]


class OutcomeRequest(BaseModel):
    outcome: str


class IngestTextRequest(BaseModel):
    filename: str = "agent-note.txt"
    text: str


class UploadResponse(BaseModel):
    reference_id: str
    reference_path: str
    original_filename: str
    created: List[str] = Field(default_factory=list)
    appended: List[str] = Field(default_factory=list)
    errors: List[str] = Field(default_factory=list)
    summary: str = ""
