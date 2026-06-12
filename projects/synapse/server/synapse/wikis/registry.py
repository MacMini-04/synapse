"""WikiRegistry: one isolated cluster (DB + vault + engines) per wiki.

The registry owns the meta DB plus a live ``WikiContext`` for every wiki. The
``default`` wiki maps onto the paths from ``config.yaml`` so existing
single-wiki installs keep working untouched. Every other wiki lives under
``cfg.wikis.root/{wiki_id}/`` — except ``local``-sync wikis, whose vault root
*is* the configured folder.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional

from ..activation.recall import RecallEngine
from ..config import SynapseConfig
from ..graph.indexer import Indexer
from ..storage.db import connect
from ..storage.repos import EdgeRepo, NoteRepo, QueryRepo, SourceFileRepo, note_id_for
from .events import EventLog
from .meta import MetaRepo, WikiRecord, connect_meta

log = logging.getLogger(__name__)

_SLUG_RE = re.compile(r"[^a-z0-9-]+")
RESERVED_IDS = {"__all__", "all", "api", "files", "master", "mcp"}


def slugify(name: str) -> str:
    slug = _SLUG_RE.sub("-", (name or "").strip().lower()).strip("-")
    return slug or "wiki"


@dataclass
class WikiContext:
    id: str
    record: WikiRecord
    cfg: SynapseConfig
    conn: object
    repos: object
    indexer: Indexer
    recall_engine: RecallEngine
    ingestor: object  # may be None
    vault_root: Path
    refs_dir: Path
    watcher: object = None
    sync_lock: threading.Lock = field(default_factory=threading.Lock)


def _build_repos(conn):
    from types import SimpleNamespace

    return SimpleNamespace(
        notes=NoteRepo(conn), edges=EdgeRepo(conn), queries=QueryRepo(conn),
        sources=SourceFileRepo(conn),
    )


class WikiRegistry:
    def __init__(self, cfg: SynapseConfig, embed_provider, ingestor) -> None:
        self.cfg = cfg
        self.embed_provider = embed_provider
        self.ingestor = ingestor
        self.meta = MetaRepo(connect_meta(cfg.wikis.meta_db_path))
        self.events = EventLog(self.meta.conn)
        self.contexts: Dict[str, WikiContext] = {}

    # ----------------------------------------------------------- lookup
    def get(self, wiki_id: str) -> WikiContext:
        ctx = self.contexts.get(wiki_id)
        if ctx is None:
            raise KeyError(wiki_id)
        return ctx

    @property
    def default(self) -> WikiContext:
        return self.contexts["default"]

    def stats(self, ctx: WikiContext) -> dict:
        conn = ctx.repos.notes.conn
        notes = conn.execute("SELECT COUNT(*) AS c FROM notes").fetchone()["c"]
        edges = conn.execute("SELECT COUNT(*) AS c FROM edges").fetchone()["c"]
        return {"notes": notes, "synapses": edges}

    def wiki_json(self, ctx: WikiContext) -> dict:
        rec = self.meta.get_wiki(ctx.id) or ctx.record
        return {
            "id": rec.id,
            "name": rec.name,
            "color": rec.color,
            "sync_type": rec.sync_type,
            "sync_config": rec.sync_config,
            "sync_status": rec.sync_status or {"state": "idle"},
            "created_at": rec.created_at,
            "stats": self.stats(ctx),
        }

    # ------------------------------------------------------------- boot
    def load(self) -> None:
        """Ensure the default wiki exists, then build a context per wiki row."""
        if self.meta.get_wiki("default") is None:
            self.meta.upsert_wiki(
                WikiRecord(id="default", name="Main", color="#d4a843", created_at=time.time())
            )
        self.ensure_master()
        for rec in self.meta.list_wikis():
            try:
                self.contexts[rec.id] = self._build_context(rec)
            except Exception:  # noqa: BLE001
                log.exception("failed to load wiki %r — skipping", rec.id)
        from . import indexnotes

        indexnotes.regenerate_master_index(self, force=True)

    def ensure_master(self) -> None:
        """Create the reserved master wiki and its structural bridges.

        Idempotent: re-running upserts the same bridge rows (``add_bridge``
        is ON CONFLICT-safe) and emits nothing after first creation.
        """
        if self.meta.get_wiki("master") is None:
            self.meta.upsert_wiki(
                WikiRecord(
                    id="master",
                    name="Master",
                    color="#d4a843",
                    sync_type="none",
                    created_at=time.time(),
                )
            )
            self.events.emit(
                "master", "wiki_created", "master wiki created", subject="master"
            )
        idx = note_id_for("index.md")
        for rec in self.meta.list_wikis():
            if rec.id == "master":
                continue
            self.meta.add_bridge("master", idx, rec.id, idx, weight=1.0, granted_by="server")
            self.meta.add_bridge(rec.id, idx, "master", idx, weight=1.0, granted_by="server")

    def _paths_for(self, rec: WikiRecord) -> tuple[Path, Path, str]:
        """Return (vault_root, refs_dir, db_path) for a wiki record."""
        if rec.id == "default":
            return (
                Path(self.cfg.vault.path).expanduser().resolve(),
                Path(self.cfg.vault.refs_dir).expanduser().resolve(),
                self.cfg.storage.db_path,
            )
        root = Path(self.cfg.wikis.root).expanduser().resolve() / rec.id
        if rec.sync_type == "local" and (rec.sync_config or {}).get("mode") != "source":
            vault = Path(rec.sync_config.get("path", root / "vault")).expanduser().resolve()
        else:
            # Source mode: the synced tree is raw material, never the vault.
            vault = root / "vault"
        return vault, root / "refs", str(root / "synapse.db")

    def _build_context(self, rec: WikiRecord) -> WikiContext:
        vault_root, refs_dir, db_path = self._paths_for(rec)
        vault_root.mkdir(parents=True, exist_ok=True)
        refs_dir.mkdir(parents=True, exist_ok=True)
        conn = connect(db_path, dimension=self.cfg.embeddings.dimension, check_same_thread=False)
        repos = _build_repos(conn)
        indexer = Indexer(
            notes=repos.notes,
            edges=repos.edges,
            embeddings=self.embed_provider,
            vault_root=vault_root,
            semantic_threshold=self.cfg.edges.semantic_threshold,
            semantic_top_k=self.cfg.edges.semantic_top_k,
        )
        indexer.scan_vault()
        return WikiContext(
            id=rec.id,
            record=rec,
            cfg=self.cfg,
            conn=conn,
            repos=repos,
            indexer=indexer,
            recall_engine=RecallEngine(repos, self.embed_provider, self.cfg),
            ingestor=self.ingestor,
            vault_root=vault_root,
            refs_dir=refs_dir,
        )

    # ---------------------------------------------------------- watchers
    def start_watchers(self) -> None:
        if not self.cfg.vault.watch:
            return
        from ..graph.watcher import VaultWatcher

        for ctx in self.contexts.values():
            if ctx.watcher is not None:
                continue
            try:
                w = VaultWatcher(ctx.indexer, ctx.vault_root)
                w.start()
                ctx.watcher = w
            except Exception:  # noqa: BLE001
                log.exception("watcher start failed for wiki %r", ctx.id)

    def stop_all(self) -> None:
        for ctx in self.contexts.values():
            if ctx.watcher is not None:
                try:
                    ctx.watcher.stop()
                except Exception:  # noqa: BLE001
                    pass
                ctx.watcher = None
            try:
                ctx.conn.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            self.meta.conn.close()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------ create/delete
    def create(
        self,
        wiki_id: Optional[str],
        name: str,
        color: Optional[str] = None,
        sync_type: str = "none",
        sync_config: Optional[dict] = None,
    ) -> WikiContext:
        wid = slugify(wiki_id or name)
        if wid in RESERVED_IDS:
            raise ValueError(f"wiki id {wid!r} is reserved")
        if self.meta.get_wiki(wid) is not None or wid in self.contexts:
            raise FileExistsError(wid)
        if sync_type not in ("none", "local", "git", "s3"):
            raise ValueError(f"unknown sync type {sync_type!r}")
        sync_config = sync_config or {}
        if sync_type == "local":
            p = Path(sync_config.get("path", "")).expanduser()
            if not p.is_dir():
                raise ValueError(f"local sync path does not exist: {p}")
            sync_config["path"] = str(p.resolve())
        rec = WikiRecord(
            id=wid,
            name=name or wid,
            color=color or "#3dbaaa",
            sync_type=sync_type,
            sync_config=sync_config,
            sync_status={"state": "idle"},
            created_at=time.time(),
        )
        self.meta.upsert_wiki(rec)

        # Pull remote content (git clone / s3 sync) before the first index pass
        # so creation errors surface immediately in sync_status.
        if sync_type in ("git", "s3"):
            from . import sync as sync_mod
            from .sources import staging_dir

            vault_root, _, _ = self._paths_for(rec)
            target = (
                staging_dir(self.cfg, wid)
                if sync_config.get("mode") == "source"
                else vault_root
            )
            status = sync_mod.pull(rec, target)
            rec.sync_status = status
            self.meta.set_sync_status(wid, status)

        ctx = self._build_context(rec)
        self.contexts[wid] = ctx
        if self.meta.get_wiki("master") is not None:
            idx = note_id_for("index.md")
            self.meta.add_bridge("master", idx, wid, idx, weight=1.0, granted_by="server")
            self.meta.add_bridge(wid, idx, "master", idx, weight=1.0, granted_by="server")
            self.events.emit(
                wid, "bridge_created", f"structural bridge master <-> {wid}",
                subject=idx, meta={"from_wiki": "master", "to_wiki": wid},
            )
            self.events.emit(
                "master", "bridge_created", f"structural bridge {wid} <-> master",
                subject=idx, meta={"from_wiki": wid, "to_wiki": "master"},
            )
        if self.cfg.vault.watch:
            self.start_watchers()
        self.events.emit(wid, "wiki_created", f"wiki '{rec.name}' created", subject=wid)
        from . import indexnotes

        indexnotes.regenerate_master_index(self)
        return ctx

    def delete(self, wiki_id: str) -> None:
        if wiki_id == "default":
            raise ValueError("the default wiki cannot be deleted")
        if wiki_id == "master":
            raise ValueError("the master wiki cannot be deleted")
        ctx = self.contexts.pop(wiki_id, None)
        if ctx is not None:
            if ctx.watcher is not None:
                try:
                    ctx.watcher.stop()
                except Exception:  # noqa: BLE001
                    pass
            try:
                ctx.conn.close()
            except Exception:  # noqa: BLE001
                pass
        self.meta.delete_wiki(wiki_id)
        self.events.emit(wiki_id, "wiki_deleted", f"wiki '{wiki_id}' deleted", subject=wiki_id)
        # The wiki's data directory is intentionally left on disk for safety.
        from . import indexnotes

        indexnotes.regenerate_master_index(self)
