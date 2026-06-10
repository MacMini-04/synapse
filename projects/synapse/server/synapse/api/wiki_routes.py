"""Wiki cluster + bridge management endpoints."""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..wikis import sync as sync_mod
from .auth import require_token

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api", dependencies=[Depends(require_token)])


def _registry(request: Request):
    reg = getattr(request.app.state, "registry", None)
    if reg is None:
        raise HTTPException(status_code=503, detail="wiki registry not ready")
    return reg


class SyncSpec(BaseModel):
    type: str = "none"  # none | local | git | s3
    path: Optional[str] = None      # local
    url: Optional[str] = None       # git
    branch: Optional[str] = None    # git
    bucket: Optional[str] = None    # s3
    prefix: Optional[str] = None    # s3
    push: bool = False              # git | s3

    def config(self) -> dict:
        cfg = {
            k: v
            for k, v in (
                ("path", self.path), ("url", self.url), ("branch", self.branch),
                ("bucket", self.bucket), ("prefix", self.prefix),
            )
            if v
        }
        if self.push:
            cfg["push"] = True
        return cfg


class WikiCreateRequest(BaseModel):
    id: Optional[str] = None
    name: str
    color: Optional[str] = None
    sync: SyncSpec = Field(default_factory=SyncSpec)


class BridgeCreateRequest(BaseModel):
    from_wiki: str
    from_note: str
    to_wiki: str
    to_note: str
    weight: float = 1.0


# ------------------------------------------------------------------ wikis
@router.get("/wikis")
def list_wikis(request: Request) -> list[dict]:
    reg = _registry(request)
    return [reg.wiki_json(ctx) for ctx in reg.contexts.values()]


@router.post("/wikis", status_code=201)
def create_wiki(request: Request, body: WikiCreateRequest) -> dict:
    reg = _registry(request)
    try:
        ctx = reg.create(
            body.id, body.name, color=body.color,
            sync_type=body.sync.type, sync_config=body.sync.config(),
        )
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=f"wiki {exc} already exists")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return reg.wiki_json(ctx)


@router.delete("/wikis/{wiki_id}", status_code=204)
def delete_wiki(request: Request, wiki_id: str) -> None:
    reg = _registry(request)
    if wiki_id not in reg.contexts:
        raise HTTPException(status_code=404, detail="wiki not found")
    try:
        reg.delete(wiki_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/wikis/{wiki_id}/sync")
def sync_wiki_now(request: Request, wiki_id: str) -> dict:
    reg = _registry(request)
    try:
        ctx = reg.get(wiki_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="wiki not found")
    sync_mod.sync_wiki(reg, ctx)
    ctx.recall_engine.invalidate()
    return reg.wiki_json(ctx)


# ---------------------------------------------------------------- bridges
@router.get("/bridges")
def list_bridges(request: Request, wiki: Optional[str] = None) -> list[dict]:
    reg = _registry(request)
    return [vars(b) for b in reg.meta.list_bridges(wiki)]


@router.post("/bridges", status_code=201)
def create_bridge(request: Request, body: BridgeCreateRequest) -> dict:
    reg = _registry(request)
    for wid, nid in ((body.from_wiki, body.from_note), (body.to_wiki, body.to_note)):
        try:
            ctx = reg.get(wid)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"wiki {wid!r} not found")
        if ctx.repos.notes.get(nid) is None:
            raise HTTPException(status_code=404, detail=f"note {nid!r} not found in wiki {wid!r}")
    b = reg.meta.add_bridge(
        body.from_wiki, body.from_note, body.to_wiki, body.to_note,
        weight=body.weight, granted_by="token",
    )
    return vars(b)


@router.delete("/bridges/{bridge_id}", status_code=204)
def delete_bridge(request: Request, bridge_id: str) -> None:
    reg = _registry(request)
    if not reg.meta.delete_bridge(bridge_id):
        raise HTTPException(status_code=404, detail="bridge not found")
