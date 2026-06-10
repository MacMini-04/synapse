"""Filesystem watcher: re-index notes when the vault changes on disk."""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from .graph import invalidate as invalidate_graph

log = logging.getLogger(__name__)


class _Handler(FileSystemEventHandler):
    def __init__(self, indexer, debounce: float = 0.5) -> None:
        self.indexer = indexer
        self.debounce = debounce
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()

    def _schedule(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(self.debounce, self._rescan)
            self._timer.daemon = True
            self._timer.start()

    def _rescan(self) -> None:
        try:
            self.indexer.scan_vault()
            invalidate_graph()
        except Exception:  # noqa: BLE001
            log.exception("watcher rescan failed")

    def on_any_event(self, event) -> None:
        if getattr(event, "is_directory", False):
            return
        src = str(getattr(event, "src_path", ""))
        if src.endswith(".md"):
            self._schedule()


class VaultWatcher:
    def __init__(self, indexer, vault_path: str | Path) -> None:
        self.indexer = indexer
        self.vault_path = Path(vault_path).expanduser().resolve()
        self._observer: Observer | None = None

    def start(self) -> None:
        self.vault_path.mkdir(parents=True, exist_ok=True)
        handler = _Handler(self.indexer)
        self._observer = Observer()
        self._observer.schedule(handler, str(self.vault_path), recursive=True)
        self._observer.start()

    def stop(self) -> None:
        if self._observer is not None:
            self._observer.stop()
            self._observer.join(timeout=2.0)
            self._observer = None
