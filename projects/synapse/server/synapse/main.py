"""FastAPI app factory + CLI entrypoint for Synapse."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from .api import librarian_routes, wiki_routes
from .api import routes as api_routes
from .config import SynapseConfig, load_config
from .embeddings.provider import get_provider

log = logging.getLogger(__name__)


def _build_ingestor(cfg):
    """Return an Ingestor, or None if no LLM key is configured."""
    from .ingest.ingestor import Ingestor, build_anthropic_client, build_openai_client

    provider = cfg.llm.provider
    try:
        if provider == "anthropic":
            client = build_anthropic_client(cfg)
        else:
            client = build_openai_client(cfg)
    except Exception as exc:  # noqa: BLE001
        log.warning("Ingestion disabled: %s", exc)
        return None
    return Ingestor(client, cfg.llm.model, max_tokens=cfg.llm.max_tokens, provider=provider)


def _start_auto_wiring(deps):
    """Start the auto-wiring background thread (one pass per wiki) if enabled."""
    import threading

    if not getattr(deps.cfg, "auto_wiring", None) or not deps.cfg.auto_wiring.enabled:
        return None

    from .activation.auto_wiring import AutoWiringDaemon

    interval = deps.cfg.auto_wiring.interval_seconds

    def _loop():
        while _loop_state["running"]:
            for ctx in list(deps.registry.contexts.values()):
                try:
                    daemon = AutoWiringDaemon(
                        repos=ctx.repos,
                        embed_provider=deps.embed_provider,
                        cfg=deps.cfg,
                    )
                    summary = daemon.run()
                    log.info(
                        "Auto-wiring[%s]: wired=%d strengthened=%d pruned=%d",
                        ctx.id,
                        summary.wired,
                        summary.strengthened,
                        summary.pruned,
                    )
                except Exception:
                    log.exception("Auto-wiring pass failed for wiki %r", ctx.id)
            time.sleep(interval)

    _loop_state = {"running": True}
    t = threading.Thread(target=_loop, daemon=True, name="auto-wiring")
    t.start()
    return _loop_state  # return state dict so lifespan can set running=False


def _bootstrap(cfg: SynapseConfig):
    """Build the full dependency graph (shared by HTTP and stdio modes).

    Every wiki is an isolated cluster (own DB + vault + engines) managed by the
    WikiRegistry; the legacy single-wiki fields below alias the default wiki.
    """
    from .wikis.librarian import LibrarianQueue
    from .wikis.registry import WikiRegistry

    embed_provider = get_provider(cfg.embeddings)
    ingestor = _build_ingestor(cfg)
    registry = WikiRegistry(cfg, embed_provider, ingestor)
    registry.load()
    default = registry.default
    librarian = (
        LibrarianQueue(registry.meta.conn, cfg.librarian.claim_timeout_seconds)
        if cfg.librarian.enabled
        else None
    )
    return SimpleNamespace(
        cfg=cfg,
        registry=registry,
        librarian=librarian,
        conn=default.conn,
        repos=default.repos,
        embed_provider=embed_provider,
        indexer=default.indexer,
        recall_engine=default.recall_engine,
        ingestor=ingestor,
        vault_root=default.vault_root,
        refs_dir=default.refs_dir,
    )


def _make_lifespan(cfg: SynapseConfig):
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        deps = _bootstrap(cfg)
        app.state.cfg = deps.cfg
        app.state.registry = deps.registry
        app.state.librarian = deps.librarian
        app.state.conn = deps.conn
        app.state.repos = deps.repos
        app.state.embed_provider = deps.embed_provider
        app.state.indexer = deps.indexer
        app.state.recall_engine = deps.recall_engine
        app.state.ingestor = deps.ingestor
        app.state.vault_root = deps.vault_root
        app.state.refs_dir = deps.refs_dir
        app.state.mcp_http_app = None

        wiring_state = None
        deps.registry.start_watchers()

        # Start auto-wiring daemon
        try:
            wiring_state = _start_auto_wiring(deps)
        except Exception:
            log.exception("auto-wiring start failed")
        app.state.wiring_state = wiring_state

        # Background sync for wikis with a sync source (git / s3 / local)
        sync_state = None
        try:
            from .wikis import sync as sync_mod

            sync_state = sync_mod.start_sync_thread(
                deps.registry, cfg.wikis.sync_interval_seconds
            )
        except Exception:
            log.exception("wiki sync thread start failed")
        app.state.sync_state = sync_state

        # Built-in librarian workers: one thread per wiki cluster.
        librarian_manager = None
        try:
            if deps.librarian is not None and cfg.librarian.workers_enabled:
                from .wikis.worker import LibrarianWorkerManager, build_brain

                librarian_manager = LibrarianWorkerManager(
                    deps.registry, deps.librarian, cfg, brain=build_brain(cfg)
                )
                librarian_manager.start()
        except Exception:
            log.exception("librarian workers start failed")
        app.state.librarian_manager = librarian_manager

        # Build the MCP streamable-HTTP app and start its session manager.
        mcp_cm = None
        try:
            from .mcp_server.server import Deps, build_mcp_server

            mcp = build_mcp_server(
                Deps(
                    cfg=deps.cfg,
                    repos=deps.repos,
                    indexer=deps.indexer,
                    recall_engine=deps.recall_engine,
                    ingestor=deps.ingestor,
                    vault_root=deps.vault_root,
                    refs_dir=deps.refs_dir,
                    registry=deps.registry,
                    librarian=deps.librarian,
                )
            )
            mcp_http_app = _mcp_http_app(mcp)
            app.state.mcp_http_app = mcp_http_app

            # FastAPI doesn't forward lifespan to mounted apps. FastMCP 3 exposes
            # the lifecycle on the returned Starlette app; legacy MCP exposed a
            # session manager directly.
            lifespan_context = getattr(
                getattr(mcp_http_app, "router", None), "lifespan_context", None
            )
            if lifespan_context:
                mcp_cm = lifespan_context(mcp_http_app)
                await mcp_cm.__aenter__()
            else:
                sm = getattr(mcp, "session_manager", None)
                if sm:
                    mcp_cm = sm.run()
                    await mcp_cm.__aenter__()
        except Exception:
            log.exception("MCP server init failed")

        try:
            yield
        finally:
            if wiring_state is not None:
                wiring_state["running"] = False
            if sync_state is not None:
                sync_state["running"] = False
            if librarian_manager is not None:
                librarian_manager.stop()
            if mcp_cm is not None:
                try:
                    await mcp_cm.__aexit__(None, None, None)
                except Exception:
                    log.exception("MCP session manager shutdown failed")
            deps.registry.stop_all()  # watchers + per-wiki conns + meta conn

    return lifespan


_PLACEHOLDER_HTML = """<!doctype html><html><head><title>Synapse</title></head>
<body style="font-family:sans-serif;max-width:640px;margin:4em auto;">
<h1>Synapse backend is running.</h1>
<p>The dashboard bundle was not found at <code>web/dist</code>. Build it
(<code>npm run build</code>) or run <code>npm run dev</code> to use the UI.</p>
<p>API is at <code>/api</code>; MCP at <code>/mcp</code>. Auth via the configured token.</p>
</body></html>"""


def _mcp_http_app(mcp):
    """Return a callable ASGI app across legacy MCP and FastMCP 3 releases."""
    legacy = getattr(mcp, "streamable_http_app", None)
    if callable(legacy):
        return legacy()
    current = getattr(mcp, "http_app", None)
    if callable(current):
        return current(path="/", stateless_http=True)
    if callable(mcp):
        return mcp
    raise TypeError("MCP server exposes no ASGI HTTP application")


def _mount_mcp(app: FastAPI) -> None:
    async def _mcp_asgi(scope, receive, send):
        mcp_app = getattr(app.state, "mcp_http_app", None)
        if mcp_app is None:
            if scope["type"] == "lifespan":
                while True:
                    msg = await receive()
                    if msg["type"] == "lifespan.startup":
                        await send({"type": "lifespan.startup.complete"})
                    elif msg["type"] == "lifespan.shutdown":
                        await send({"type": "lifespan.shutdown.complete"})
                        return
                return
            await send({"type": "http.response.start", "status": 503,
                        "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"MCP not ready"})
            return
        await mcp_app(scope, receive, send)

    app.mount("/mcp", _mcp_asgi)


def _mount_static(app: FastAPI, cfg: SynapseConfig) -> None:
    # Original uploaded files (reference material).
    refs_dir = Path(cfg.vault.refs_dir).expanduser().resolve()
    refs_dir.mkdir(parents=True, exist_ok=True)
    app.mount("/files", StaticFiles(directory=str(refs_dir)), name="files")

    # Built dashboard, if present. Use an SPA-fallback so client-side routes
    # (/graph, /recall, ...) resolve to index.html on direct load / refresh.
    candidates = [Path("web/dist"), Path(__file__).resolve().parent.parent.parent / "web" / "dist"]
    dist = next((c for c in candidates if c.exists()), None)
    if dist is not None:
        from starlette.exceptions import HTTPException as _StarletteHTTPException

        class _SPAStatics(StaticFiles):
            # Never swallow API-ish 404s: serving (cacheable) index.html for
            # /api/* poisons browser caches and masks missing endpoints.
            _NO_FALLBACK = ("api/", "files/", "mcp/")

            def _spa_path(self, path: str) -> bool:
                return not path.lstrip("/").startswith(self._NO_FALLBACK)

            async def get_response(self, path, scope):
                try:
                    resp = await super().get_response(path, scope)
                except _StarletteHTTPException as exc:
                    if exc.status_code == 404 and self._spa_path(path):
                        return await super().get_response("index.html", scope)
                    raise
                if resp.status_code == 404 and self._spa_path(path):
                    return await super().get_response("index.html", scope)
                return resp

        app.mount("/", _SPAStatics(directory=str(dist), html=True), name="dashboard")
    else:
        @app.get("/", response_class=HTMLResponse, include_in_schema=False)
        def _placeholder() -> str:
            return _PLACEHOLDER_HTML


def create_app(cfg: SynapseConfig) -> FastAPI:
    app = FastAPI(title="Synapse", version="0.1.0", lifespan=_make_lifespan(cfg))
    app.state.cfg = cfg  # so auth works pre-lifespan

    # Allow agents / browser clients to call the retrieval API cross-origin.
    from fastapi.middleware.cors import CORSMiddleware

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(api_routes.router)
    app.include_router(wiki_routes.router)
    app.include_router(librarian_routes.router)
    _mount_mcp(app)
    _mount_static(app, cfg)
    return app


# ----------------------------------------------------------------- CLI
def _run_stdio(cfg: SynapseConfig) -> None:
    from .mcp_server.server import Deps, build_mcp_server

    deps = _bootstrap(cfg)
    mcp = build_mcp_server(
        Deps(
            cfg=deps.cfg, repos=deps.repos, indexer=deps.indexer,
            recall_engine=deps.recall_engine, ingestor=deps.ingestor,
            vault_root=deps.vault_root, refs_dir=deps.refs_dir,
            registry=deps.registry,
        )
    )
    run_fn = getattr(mcp, "run", None)
    if run_fn is None:  # pragma: no cover
        print("MCP server has no run method", file=sys.stderr)
        sys.exit(1)
    run_fn()


def cli() -> None:  # pragma: no cover
    parser = argparse.ArgumentParser(prog="synapse")
    parser.add_argument("--config", type=str, default=None)
    parser.add_argument("--stdio", action="store_true", help="Run MCP over stdio only.")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)
    cfg = load_config(args.config)

    if args.stdio:
        _run_stdio(cfg)
        return

    import uvicorn

    uvicorn.run(create_app(cfg), host=cfg.server.host, port=cfg.server.port)


if __name__ == "__main__":  # pragma: no cover
    cli()
