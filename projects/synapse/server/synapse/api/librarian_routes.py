"""Agent librarian endpoints — HTTP polling model (TODO §6).

Agents poll ``GET /api/librarian/tasks`` (which atomically claims the next
pending task) and report back via ``POST /api/librarian/complete/{task_id}``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from ..wikis.librarian import requeue_extract, task_note_ids
from ..wikis.results import RESULT_CONTRACTS, ResultError, apply_result
from .auth import require_token

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/librarian", dependencies=[Depends(require_token)])


def _queue(request: Request):
    q = getattr(request.app.state, "librarian", None)
    if q is None:
        raise HTTPException(status_code=503, detail="librarian disabled")
    return q


def _emit_event(request: Request, wiki_id: str, kind: str, line: str, *,
                actor: str = "server", subject=None, meta=None) -> None:
    """Emit an event if the registry has an EventLog (Phase 1); never raises."""
    reg = getattr(request.app.state, "registry", None)
    events = getattr(reg, "events", None)
    if events is None:
        return
    try:
        events.emit(wiki_id, kind, line, actor=actor, subject=subject, meta=meta)
    except Exception:  # noqa: BLE001
        log.exception("event emit failed")


class TaskCreateRequest(BaseModel):
    wiki_id: str = "default"
    task_type: str
    payload: dict = {}


class CompleteRequest(BaseModel):
    result: Optional[dict] = None
    error: Optional[str] = None


@router.get("/tasks")
async def poll_task(
    request: Request,
    wiki: Optional[str] = Query(default=None, description="restrict to one wiki"),
    agent: str = Query(default="anonymous", description="agent identifier"),
    types: Optional[str] = Query(default=None, description="comma-separated task types"),
    wait: int = Query(default=0, ge=0,
                      description="long-poll seconds (clamped to 60); 0 returns immediately"),
) -> dict:
    """Claim and return the next pending task (oldest first), or ``{"task": null}``.

    With ``wait > 0`` the request is held for up to ``wait`` seconds (max 60),
    re-checking the queue once per second, so agents do not hammer the server.
    Tests use ``wait=0`` (the default) — the suite never sleeps here.
    """
    type_list = [t.strip() for t in types.split(",") if t.strip()] if types else None
    queue = _queue(request)
    deadline = time.monotonic() + min(wait, 60)
    task = queue.claim_next(wiki_id=wiki, agent=agent, types=type_list)
    while task is None and time.monotonic() < deadline:
        await asyncio.sleep(1.0)
        task = queue.claim_next(wiki_id=wiki, agent=agent, types=type_list)
    if task is not None:
        _emit_event(
            request, task["wiki_id"], "task_claimed",
            f"{task['task_type']} task claimed by {agent}",
            actor=f"agent:{agent}", subject=task["id"],
        )
    return {"task": task}


@router.post("/complete/{task_id}")
def complete_task(request: Request, task_id: str, body: CompleteRequest) -> dict:
    """Apply an agent's result server-side, or record its failure.

    404 unknown task; 409 task not claimed (or already finished); 422 invalid
    result — the task STAYS claimed so the agent can fix and re-post (or time
    out back to pending). Errors complete the task as failed; failed extract
    tasks are re-enqueued up to 3 attempts.
    """
    queue = _queue(request)
    task = queue.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    actor = f"agent:{task.get('claimed_by') or 'anonymous'}"

    if body.error:
        try:
            done = queue.complete(task_id, error=body.error)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        requeued = None
        if task["task_type"] == "extract":
            requeued = requeue_extract(queue, task)
        _emit_event(
            request, task["wiki_id"], "task_failed",
            f"{task['task_type']} task failed: {body.error}"[:200],
            actor=actor, subject=task_id,
            meta={"requeued": requeued["id"] if requeued else None},
        )
        return {"task": done, "applied": None}

    if task["status"] != "claimed":
        raise HTTPException(
            status_code=409, detail=f"task is not claimed (status: {task['status']})"
        )
    if body.result is None:
        # Stays claimed: the agent must send a result or an error.
        raise HTTPException(status_code=422, detail="provide result or error")

    reg = getattr(request.app.state, "registry", None)
    if reg is None:
        raise HTTPException(status_code=503, detail="wiki registry unavailable")
    try:
        ctx = reg.get(task["wiki_id"])
    except KeyError:
        raise HTTPException(status_code=404, detail=f"wiki {task['wiki_id']!r} not found")

    try:
        applied = apply_result(reg, ctx, task, body.result)
    except ResultError as exc:
        # Task stays claimed; the agent can fix the result and re-post.
        raise HTTPException(status_code=422, detail=str(exc))
    done = queue.complete(task_id, result=body.result)
    _emit_event(
        request, task["wiki_id"], "task_completed",
        f"{task['task_type']} task completed", actor=actor, subject=task_id,
        meta={"note_ids": task_note_ids(task)},
    )
    return {"task": done, "applied": applied}


@router.post("/tasks", status_code=201)
def enqueue_task(request: Request, body: TaskCreateRequest) -> dict:
    reg = getattr(request.app.state, "registry", None)
    if reg is not None and body.wiki_id not in reg.contexts:
        raise HTTPException(status_code=404, detail=f"wiki {body.wiki_id!r} not found")
    try:
        return _queue(request).enqueue(body.wiki_id, body.task_type, body.payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/activity")
def activity(request: Request) -> dict:
    """Live librarian work: active agents (derived from claims) + claimed/recent tasks."""
    from ..wikis.librarian import task_note_ids

    q = getattr(request.app.state, "librarian", None)
    if q is None:
        return {"agents": [], "active": [], "recent": []}
    active_tasks = q.active()
    agents = [
        {
            "agent": t["claimed_by"], "wiki_id": t["wiki_id"],
            "task_type": t["task_type"], "task_id": t["id"],
            "claimed_at": t["claimed_at"],
        }
        for t in active_tasks
    ]
    active = [
        {
            "task_id": t["id"], "wiki_id": t["wiki_id"], "task_type": t["task_type"],
            "agent": t["claimed_by"], "note_ids": task_note_ids(t),
            "claimed_at": t["claimed_at"],
        }
        for t in active_tasks
    ]
    recent = [
        {
            "task_id": t["id"], "wiki_id": t["wiki_id"], "task_type": t["task_type"],
            "note_ids": task_note_ids(t), "status": t["status"],
            "completed_at": t["completed_at"],
        }
        for t in q.recent()
    ]
    return {"agents": agents, "active": active, "recent": recent}


@router.get("/queue")
def view_queue(
    request: Request,
    wiki: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
) -> dict:
    q = _queue(request)
    return {"tasks": q.list(wiki_id=wiki, limit=limit), "counts": q.counts(wiki_id=wiki)}


@router.get("/help")
def agent_help(request: Request) -> dict:
    """Machine-readable agent contract: a cold agent needs nothing out-of-band.

    Poll, read, work: every task type's payload shape, result schema, and a
    worked example, plus auth and endpoint notes (spec §5.2).
    """
    return {
        "task_types": RESULT_CONTRACTS,
        "auth": {
            "header": "Authorization: Bearer <token>",
            "alternatives": ["X-Synapse-Token: <token>", "?token=<token>"],
            "note": "Use the server's configured auth token; auth is disabled "
                    "when the configured token is empty.",
        },
        "endpoints": {
            "claim": "GET /api/librarian/tasks?wiki=&agent=<name>&types=<csv>&wait=<seconds, max 60>",
            "complete": 'POST /api/librarian/complete/{task_id} with JSON '
                        '{"result": {...}} or {"error": "..."} — 422 means fix '
                        "the result and re-post (the task stays claimed)",
            "enqueue": 'POST /api/librarian/tasks with JSON {"wiki_id", "task_type", "payload"}',
            "queue": "GET /api/librarian/queue?wiki=&limit=",
            "activity": "GET /api/librarian/activity",
            "help": "GET /api/librarian/help",
        },
    }
