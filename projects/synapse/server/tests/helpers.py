"""Test helpers: a fake HTTP librarian agent driving the real claim/complete cycle."""

from __future__ import annotations

AUTH = {"Authorization": "Bearer change-me-local-token"}


def _canned_result(task: dict) -> dict:
    """A valid result for each agent-facing task type (matches RESULT_CONTRACTS)."""
    payload = task.get("payload") or {}
    t = task["task_type"]
    if t == "summarize":
        target = payload.get("path") or payload.get("note_id") or "note"
        return {"summary": f"Canned summary of {target}."}
    if t == "tag":
        return {"tags": ["canned", "fake-agent"]}
    if t == "link":
        return {"links": [c["path"] for c in payload.get("candidates") or []]}
    if t == "extract":
        name = payload.get("source_path") or "file"
        return {
            "title": f"File: {name}",
            "tags": ["extracted"],
            "body": f"# {name}\n\nContents described by the fake agent.\n",
        }
    if t == "enrich_index":
        entries = payload.get("entries") or []
        keys = [e.get("key") or e.get("path") for e in entries if isinstance(e, dict)]
        return {"overview": "A canned overview.", "entries": {k: "One-liner." for k in keys if k}}
    if t == "bridge":
        return {"bridges": []}
    if t == "digest":
        return {"title": f"Digest {payload.get('date', '')}".strip(), "body": "## Canned digest\n\nNothing happened.\n"}
    if t == "curate":
        return {"findings": []}
    return {}


def fake_agent(client, *, wiki=None, types=None, agent="fake-agent", results=None, max_tasks=20):
    """Drive the real HTTP claim/complete cycle with canned per-type results.

    Claims via GET /api/librarian/tasks (wait=0 — tests never sleep) and
    completes via POST /api/librarian/complete/{id}. ``results`` optionally
    overrides the canned result per task type: a dict mapping task_type to
    either a result dict or a callable(task) -> result dict.
    Returns the JSON bodies of the completion responses, in claim order.
    """
    completed = []
    for _ in range(max_tasks):
        params = {"agent": agent, "wait": 0}
        if wiki:
            params["wiki"] = wiki
        if types:
            params["types"] = ",".join(types)
        task = client.get("/api/librarian/tasks", headers=AUTH, params=params).json()["task"]
        if task is None:
            break
        override = (results or {}).get(task["task_type"])
        result = override(task) if callable(override) else (override or _canned_result(task))
        r = client.post(
            f"/api/librarian/complete/{task['id']}", headers=AUTH, json={"result": result}
        )
        r.raise_for_status()
        completed.append(r.json())
    return completed
