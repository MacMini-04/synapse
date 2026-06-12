"""SQLite schema + migration runner.

The graph is a single global "brain": notes are neurons, edges are synapses.
A note's ``kind`` is either ``note`` (a concept/memory written by the LLM or a
human) or ``reference`` (a node standing in for an original uploaded file that
notes link back to). ``source_ref`` records the reference rel_path a note was
derived from.
"""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 4

# The vec0 virtual table is created separately; its column type depends on the
# configured embedding dimension.
CORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS notes (
  id TEXT PRIMARY KEY,
  rel_path TEXT NOT NULL UNIQUE,
  title TEXT,
  tags TEXT,
  content TEXT,
  content_hash TEXT,
  kind TEXT NOT NULL DEFAULT 'note',
  source_ref TEXT,
  mtime REAL,
  indexed_at REAL
);

CREATE TABLE IF NOT EXISTS edges (
  src TEXT NOT NULL,
  dst TEXT NOT NULL,
  weight REAL NOT NULL DEFAULT 1.0,
  edge_type TEXT NOT NULL,
  PRIMARY KEY (src, dst, edge_type)
);

CREATE TABLE IF NOT EXISTS queries (
  id TEXT PRIMARY KEY,
  text TEXT,
  embedding BLOB,
  outcome TEXT,
  created_at REAL
);

-- Timestamps for note creation (used by recency-weighted recall)
CREATE TABLE IF NOT EXISTS note_meta (
  note_id TEXT PRIMARY KEY,
  created_at REAL NOT NULL DEFAULT 0,
  last_recall_at REAL,
  recall_count INTEGER NOT NULL DEFAULT 0,
  FOREIGN KEY (note_id) REFERENCES notes(id) ON DELETE CASCADE
);

-- The persisted firing sequence/pattern: which neuron fired, at what step,
-- with what activation, for a given query.
CREATE TABLE IF NOT EXISTS firings (
  query_id TEXT NOT NULL,
  note_id TEXT NOT NULL,
  activation REAL NOT NULL,
  step INTEGER NOT NULL,
  PRIMARY KEY (query_id, note_id)
);

-- Learned edge weights and head matrices for the advanced engine
CREATE TABLE IF NOT EXISTS edge_learned_weights (
  key TEXT PRIMARY KEY,
  blob BLOB
);

-- Auto-wiring log: what the daemon discovered and wired
CREATE TABLE IF NOT EXISTS auto_wiring_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_at REAL NOT NULL,
  source TEXT NOT NULL,
  target TEXT NOT NULL,
  edge_type TEXT NOT NULL,
  weight REAL NOT NULL,
  reason TEXT
);

-- Query projection vectors: learned mappings from query embeddings to head preferences
CREATE TABLE IF NOT EXISTS query_projections (
  id TEXT PRIMARY KEY,
  query_hash TEXT NOT NULL,
  projection BLOB NOT NULL,
  recall_count INTEGER NOT NULL DEFAULT 1,
  last_used REAL NOT NULL,
  avg_rank REAL
);

-- Source-mode sync ledger: one row per raw file in the wiki's sync source.
CREATE TABLE IF NOT EXISTS source_files (
  path TEXT PRIMARY KEY,
  content_hash TEXT NOT NULL,
  size INTEGER NOT NULL,
  ref_id TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'active',  -- active|deleted_upstream|skipped|failed
  extracted_hash TEXT,
  last_seen REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(src);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst);
CREATE INDEX IF NOT EXISTS idx_notes_kind ON notes(kind);
CREATE INDEX IF NOT EXISTS idx_firings_query ON firings(query_id);
CREATE INDEX IF NOT EXISTS idx_wiring_run ON auto_wiring_log(run_at);
CREATE INDEX IF NOT EXISTS idx_query_proj_hash ON query_projections(query_hash);
"""


def _vec_table_sql(dimension: int) -> str:
    return (
        f"CREATE VIRTUAL TABLE IF NOT EXISTS note_vec USING vec0("
        f"note_id TEXT PRIMARY KEY, embedding FLOAT[{dimension}])"
    )


def migrate(conn: sqlite3.Connection, dimension: int = 384) -> int:
    """Apply migrations stepwise. Returns the final schema version."""
    cur = conn.execute("PRAGMA user_version")
    current = cur.fetchone()[0]
    if current >= SCHEMA_VERSION:
        return current

    # v0 -> v1: base schema
    if current < 1:
        conn.executescript(CORE_SCHEMA)
        try:
            conn.execute(_vec_table_sql(dimension))
        except sqlite3.OperationalError as e:
            raise RuntimeError(
                "Failed to create vec0 virtual table — is sqlite-vec loaded?"
            ) from e
        current = 1

    # v1 -> v2: note_meta table
    if current < 2:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS note_meta ("
            "note_id TEXT PRIMARY KEY, created_at REAL NOT NULL DEFAULT 0, "
            "last_recall_at REAL, recall_count INTEGER NOT NULL DEFAULT 0, "
            "FOREIGN KEY (note_id) REFERENCES notes(id) ON DELETE CASCADE)"
        )
        current = 2

    # v2 -> v3: learned weights, auto-wiring log, query projections
    if current < 3:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS edge_learned_weights ("
            "key TEXT PRIMARY KEY, blob BLOB)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS auto_wiring_log ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, run_at REAL NOT NULL, "
            "source TEXT NOT NULL, target TEXT NOT NULL, "
            "edge_type TEXT NOT NULL, weight REAL NOT NULL, reason TEXT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS query_projections ("
            "id TEXT PRIMARY KEY, query_hash TEXT NOT NULL, "
            "projection BLOB NOT NULL, recall_count INTEGER NOT NULL DEFAULT 1, "
            "last_used REAL NOT NULL, avg_rank REAL)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_wiring_run ON auto_wiring_log(run_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_query_proj_hash ON query_projections(query_hash)")
        current = 3

    # v3 -> v4: source_files ledger for source-mode sync
    if current < 4:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS source_files ("
            "path TEXT PRIMARY KEY, content_hash TEXT NOT NULL, "
            "size INTEGER NOT NULL, ref_id TEXT NOT NULL, "
            "state TEXT NOT NULL DEFAULT 'active', extracted_hash TEXT, "
            "last_seen REAL NOT NULL)"
        )
        current = 4

    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()
    return SCHEMA_VERSION
