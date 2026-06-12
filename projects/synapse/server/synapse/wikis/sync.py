"""Per-wiki vault sync: local folder, git repo, or S3 bucket.

Pull-first, last-writer-wins on pull. Failures never raise into callers —
they land in the wiki's ``sync_status`` JSON so the UI can surface them.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
import time
from pathlib import Path

from ..graph.graph import invalidate as invalidate_graph
from .meta import WikiRecord

log = logging.getLogger(__name__)

_GIT_TIMEOUT = 120
_S3_TIMEOUT = 600


def _ok(detail: str = "") -> dict:
    now = time.time()
    return {"state": "ok", "detail": detail, "last_sync_at": now, "last_ok_at": now}


def _err(detail: str) -> dict:
    return {"state": "error", "detail": detail[:500], "last_sync_at": time.time()}


def _run(cmd: list[str], cwd: Path | None = None, timeout: int = _GIT_TIMEOUT) -> str:
    proc = subprocess.run(
        cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=timeout,
    )
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise RuntimeError(f"{' '.join(cmd[:3])} failed: {tail}")
    return proc.stdout


# ------------------------------------------------------------------ git
def _git_pull(rec: WikiRecord, vault_root: Path) -> dict:
    url = rec.sync_config.get("url")
    if not url:
        return _err("git sync requires a repo url")
    branch = rec.sync_config.get("branch")
    if not (vault_root / ".git").exists():
        vault_root.mkdir(parents=True, exist_ok=True)
        cmd = ["git", "clone", "--depth", "1"]
        if branch:
            cmd += ["--branch", branch]
        cmd += [url, str(vault_root)]
        _run(cmd)
        return _ok(f"cloned {url}")
    _run(["git", "-C", str(vault_root), "pull", "--rebase", "--autostash"])
    return _ok("pulled")


def _git_push(rec: WikiRecord, vault_root: Path) -> str:
    _run(["git", "-C", str(vault_root), "add", "-A"])
    dirty = _run(["git", "-C", str(vault_root), "status", "--porcelain"]).strip()
    if not dirty:
        return "nothing to push"
    _run(["git", "-C", str(vault_root), "commit", "-m", "synapse sync"])
    _run(["git", "-C", str(vault_root), "push"])
    return "pushed"


# ------------------------------------------------------------------- s3
def _s3_uri(rec: WikiRecord) -> str:
    bucket = rec.sync_config.get("bucket", "").replace("s3://", "").strip("/")
    prefix = rec.sync_config.get("prefix", "").strip("/")
    return f"s3://{bucket}/{prefix}".rstrip("/")


def _s3_transfer(src: str, dst: str) -> None:
    if shutil.which("aws"):
        _run(["aws", "s3", "sync", src, dst], timeout=_S3_TIMEOUT)
        return
    try:
        import boto3  # noqa: PLC0415
    except ImportError as exc:
        raise RuntimeError("s3 sync needs the aws CLI on PATH or boto3 installed") from exc

    s3 = boto3.client("s3")

    def _split(uri: str) -> tuple[str, str]:
        rest = uri[len("s3://"):]
        bucket, _, prefix = rest.partition("/")
        return bucket, prefix

    if src.startswith("s3://"):
        bucket, prefix = _split(src)
        root = Path(dst)
        paginator = s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                rel = obj["Key"][len(prefix):].lstrip("/")
                if not rel or rel.endswith("/"):
                    continue
                target = root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                s3.download_file(bucket, obj["Key"], str(target))
    else:
        bucket, prefix = _split(dst)
        root = Path(src)
        for f in root.rglob("*"):
            if f.is_file() and ".git" not in f.parts:
                key = f"{prefix}/{f.relative_to(root)}".lstrip("/")
                s3.upload_file(str(f), bucket, key)


def _s3_pull(rec: WikiRecord, vault_root: Path) -> dict:
    if not rec.sync_config.get("bucket"):
        return _err("s3 sync requires a bucket")
    vault_root.mkdir(parents=True, exist_ok=True)
    _s3_transfer(_s3_uri(rec), str(vault_root))
    return _ok("pulled from s3")


# ------------------------------------------------------------- dispatch
def pull(rec: WikiRecord, vault_root: Path) -> dict:
    """Bring remote content into the vault. Never raises."""
    try:
        if rec.sync_type == "git":
            return _git_pull(rec, vault_root)
        if rec.sync_type == "s3":
            return _s3_pull(rec, vault_root)
        if rec.sync_type == "local":
            return _ok("local folder rescanned")
        return _ok("nothing to sync")
    except Exception as exc:  # noqa: BLE001
        log.exception("sync pull failed for wiki %r", rec.id)
        return _err(str(exc))


def sync_wiki(registry, ctx) -> dict:
    """Full sync cycle for one wiki.

    Vault mode (default): pull -> rescan -> optional push.
    Source mode (sync_config mode == "source"): pull into the scan dir
    (staging for git/s3, the configured folder for local) -> reconcile raw
    files. Source mode is pull-only — push is always skipped.
    """
    rec = registry.meta.get_wiki(ctx.id) or ctx.record
    if rec.sync_type == "none":
        return rec.sync_status or {"state": "idle"}
    if not ctx.sync_lock.acquire(blocking=False):
        return {**(rec.sync_status or {}), "state": "syncing"}
    events = getattr(registry, "events", None)
    try:
        registry.meta.set_sync_status(ctx.id, {**(rec.sync_status or {}), "state": "syncing"})
        if events is not None:
            events.emit(
                ctx.id, "sync_started",
                f"sync started ({rec.sync_type})", subject=rec.sync_type,
            )
        source_mode = (rec.sync_config or {}).get("mode") == "source"
        stats = None
        if source_mode:
            from .indexnotes import regenerate_index
            from .sources import reconcile_source, scan_dir_for

            status = pull(rec, scan_dir_for(registry, ctx))
            if status.get("state") == "ok":
                try:
                    stats = reconcile_source(registry, ctx)
                    regenerate_index(registry, ctx)
                except Exception as exc:  # noqa: BLE001
                    log.exception("source reconcile failed for wiki %r", ctx.id)
                    status = _err(f"reconcile failed: {exc}")
        else:
            status = pull(rec, ctx.vault_root)
            try:
                ctx.indexer.scan_vault()
                invalidate_graph()
            except Exception as exc:  # noqa: BLE001
                log.exception("post-sync rescan failed for wiki %r", ctx.id)
                status = _err(f"rescan failed: {exc}")
            if status.get("state") == "ok" and rec.sync_config.get("push"):
                try:
                    if rec.sync_type == "git":
                        status = _ok(_git_push(rec, ctx.vault_root))
                    elif rec.sync_type == "s3":
                        _s3_transfer(str(ctx.vault_root), _s3_uri(rec))
                        status = _ok("synced both ways")
                except Exception as exc:  # noqa: BLE001
                    log.exception("sync push failed for wiki %r", ctx.id)
                    status = _err(f"push failed: {exc}")
        registry.meta.set_sync_status(ctx.id, status)
        if events is not None:
            meta = {**status, "stats": stats} if stats is not None else dict(status)
            events.emit(
                ctx.id, "sync_finished", _finish_line(status, stats),
                subject=rec.sync_type, meta=meta,
            )
        return status
    finally:
        ctx.sync_lock.release()


def _finish_line(status: dict, stats) -> str:
    """One-line human summary for the sync_finished event."""
    if status.get("state") != "ok":
        return f"sync failed: {status.get('detail', '')}"
    if stats is None:
        detail = status.get("detail", "")
        return f"sync finished: {detail}" if detail else "sync finished"
    return (
        f"sync finished: {stats['new']} new, {stats['changed']} changed, "
        f"{stats['removed']} removed, {stats['skipped']} skipped"
    )


def start_sync_thread(registry, interval_seconds: int) -> dict:
    """Background loop syncing every wiki that has a sync source configured."""
    state = {"running": True}

    def _loop() -> None:
        last = 0.0
        while state["running"]:
            if time.time() - last >= interval_seconds:
                last = time.time()
                for ctx in list(registry.contexts.values()):
                    rec = registry.meta.get_wiki(ctx.id)
                    if rec is None or rec.sync_type == "none":
                        continue
                    try:
                        sync_wiki(registry, ctx)
                    except Exception:  # noqa: BLE001
                        log.exception("background sync failed for wiki %r", ctx.id)
                from . import indexnotes

                if indexnotes.master_regen_due():
                    indexnotes.regenerate_master_index(registry)
            time.sleep(1.0)

    t = threading.Thread(target=_loop, daemon=True, name="wiki-sync")
    t.start()
    return state
