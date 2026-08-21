# Synapse Enterprise Document Librarian

## Executive scope

This design turns Synapse into a source-preserving document catalog and compounding
Karpathy-style wiki for approximately 1.5 TB of enterprise information.

The governing rule is **inventory first, derive knowledge second, mutate sources
last**. Initial automation is read-only. No source is renamed, moved, overwritten,
or deleted by inventory, fingerprinting, extraction, or wiki compilation.

## Outcomes

1. Every observed source receives a stable `doc_…` identifier and provenance card.
2. Repeated scans are idempotent and resumable through SQLite.
3. Likely duplicates can be grouped cheaply; exact duplicates require full SHA-256.
4. Every derived entity, concept, comparison, or query page cites source cards.
5. Rename suggestions are stored as audited proposals, never silently applied.
6. Independent business domains remain separate wiki clusters unless an
   explicit bridge is approved.

## Authoritative storage boundary

Synapse is authoritative for derived knowledge: curated Markdown pages,
wikilinks, confidence and contradiction state, provenance citations, and
approved cross-wiki bridges. The Markdown vault is durable and portable; the
Synapse graph database is a rebuildable retrieval index.

Original business documents remain authoritative in their source systems.
The catalog stores current source state plus an immutable observation ledger,
allowing every provenance card to be rebuilt without copying an entire source
estate into the wiki. Tenant or company membership never creates an implicit
bridge: a bridge is a separately approved knowledge relationship, not a grant
of access to the underlying source.

## Source model

Each connector emits a `SourceItem` with:

- `source_system`: `sharepoint`, `onedrive`, `dropbox`, `local`, `email`, etc.
- `source_key`: the source system's immutable locator.
- `source_uri`: a reviewable link or local URI.
- original filename, byte size, modification version, MIME type.
- optional SHA-256 or quick fingerprint.
- connector-specific metadata such as SharePoint drive/item IDs and eTags.

The stable v1 `document_id` is minted from `wiki_id + source_system + source_key`;
it never uses a proposed filename. In this pilot it identifies a **source occurrence**,
not a deduplicated logical document. This intentionally isolates business clusters
even if two systems expose the same locator text. For SharePoint, use
tenant/site/drive/item IDs—not the path—so renames do not create a new identity.
For a local pilot, the relative path is the locator and content fingerprints
reconcile likely renames or duplicates later.

Before mutation-scale production, schema v2 should normalize four identities:

- `source_occurrence_id`: one provider item with permissions and locator history;
- `document_id`: a reversible logical-document grouping across occurrences;
- `document_version_id`: one observed business version;
- `content_id`: an exact byte identity keyed by full SHA-256.

This prevents an exact duplicate from erasing independent provenance or access
controls, and it lets entity resolution and document grouping change without
rewriting immutable evidence.

## Three-layer wiki mapping

### Layer 1: immutable source cards

`raw/sources/<document-id>/<observation-id>.md` records the source pointer,
original name, size, source version, and fingerprints. Each observation card is
immutable; a changed source creates a new observation rather than rewriting prior
provenance. This does not copy a 1.5 TB corpus into Git or the
wiki. The source system remains authoritative.

### Layer 2: compiled knowledge

Synapse librarian workers create or update:

- `entities/`: people, organizations, projects, properties, counterparties.
- `concepts/`: policies, obligations, processes, systems, recurring topics.
- `comparisons/`: conflicting versions, bids, terms, or alternatives.
- `queries/`: valuable synthesized answers worth preserving.

Every derived paragraph or page cites one or more source cards. Passing mentions
do not create pages; central concepts or concepts corroborated by two sources do.
Contradictions remain explicit rather than being overwritten.

### Layer 3: schema and governance

`SCHEMA.md`, `index.md`, and `log.md` define naming, taxonomy, confidence,
contradiction, provenance, and review rules.

## Catalog schema

The implementation lives in `synapse.catalog` and persists:

- `documents`: canonical observations, hashes, statuses, and rename proposals.
- `document_observations`: immutable snapshots for every distinct observed
  source version; these rebuild the complete provenance-card history.
- `inventory_runs`: resumable run ledger and summary.
- `document_events`: append-only audit events.

The portable JSONL contract is `docs/document-record.schema.json`.

### Lifecycle states

- `ingest_status`: `inventoried` while currently observed or `missing` after an
  error-free reconciliation no longer sees the occurrence; later phases add
  extraction and wiki states without changing source identity.
- `rename_status`: `not_proposed` or `proposed` in the implemented pilot.
- Applying a rename is intentionally absent. A future apply path must require an
  approved proposal, exact current source version, collision check, rollback
  ledger, and read-back.

## Hashing strategy for 1.5 TB

Do not full-hash the entire estate on day one.

1. **Metadata pass (`none`)** — enumerate IDs, paths, versions, sizes, and types.
2. **Quick fingerprint (`quick`)** — hash size + first/last 1 MiB for likely
   duplicate clustering. This is not proof of equality.
3. **Full SHA-256 (`full`)** — use for duplicate candidates, high-value records,
   and files entering an approved mutation workflow.

For cloud systems, prefer provider hashes when their semantics are documented;
do not equate an eTag with a content hash.

## Connector plan

### Implemented

- Local read-only recursive inventory.
- Generic `SourceItem` API for cloud connector output.
- Stable minting, SQLite catalog, JSONL export, wiki scaffold/source cards.
- None/quick/full hashing modes.
- Audited rename proposals with unsafe-path rejection.

### Next adapters

1. **SharePoint/OneDrive**
   - Enumerate sites, drives, folders, and items with Graph delta pagination.
   - Key by tenant/site/drive/item ID.
   - Persist delta links as connector secrets/state, never in the wiki.
   - Fetch content only for an approved extraction/hash batch.
2. **Dropbox/file shares**
   - Use provider IDs/revision IDs where available.
   - Preserve business/account boundary in `source_key`.
3. **Mail and Teams attachments**
   - Treat message/attachment IDs and hosted-content IDs as provenance.
   - Resolve actual bytes before content analysis; metadata is not content.
4. **Scanned documents**
   - Queue OCR separately and retain extraction confidence/page coverage.

## Rollout plan

### Phase 0 — policy and source map

Confirm, per company and repository:

- authoritative source, owners, and read boundaries;
- document classes and required metadata;
- date authority and naming policy;
- retention, legal hold, records, and sensitivity rules;
- who may approve renames/moves and what requires dual approval.

Deliverable: approved source registry and schema version 1.

### Phase 1 — metadata-only pilot

- Select one bounded library or 1,000–10,000 representative files.
- Run metadata inventory with no hashes and no content extraction.
- Re-run to prove idempotency and delta behavior.
- Reconcile counts against the source system.

Gate: 100% count reconciliation, zero source mutations, recoverable run ledger.

### Phase 2 — fingerprints and duplicate candidates

- Quick-fingerprint files in throttled batches.
- Full-hash only candidate duplicate groups.
- Classify same-content/different-name, same-name/different-content, revisions,
  and related-but-distinct records.

Gate: human review of duplicate categories; no deletion automation.

### Phase 3 — extraction and source cards

- Extract text/OCR into bounded task artifacts.
- Emit source cards for every item.
- Record extraction method, confidence, page coverage, and error states.

Gate: representative QA across PDF, scan, Office, image, archive, and unsupported
formats; private content remains in authorized storage only.

### Phase 4 — wiki compilation

- Batch sources by domain.
- Orient on `SCHEMA.md`, `index.md`, and recent `log.md` before each batch.
- Update existing pages before creating new pages.
- Add reciprocal wikilinks, confidence, contradictions, and source markers.

Gate: no orphan pages, no broken links, controlled tag taxonomy, provenance on all
substantive claims.

### Phase 5 — rename proposals

- Generate proposed names from approved class/date/entity rules.
- Store rationale, confidence, source facts, and collision status.
- Export review CSV/JSONL; do not apply.

Gate: measured acceptance rate by class and explicit named approver.

### Phase 6 — reversible mutation

Future work only after separate approval:

- verify source ID/eTag/hash immediately before mutation;
- reserve collision-free destination;
- record before/after locator and rollback operation;
- apply one bounded batch;
- read back exact target and verify links/permissions;
- stop on drift, ambiguity, permission change, or legal hold.

## Operational limits

- The implemented catalog does not enqueue existing Synapse LLM librarian tasks.
  The current worker/apply path still writes notes and rebuilds graph state in
  separate commits; production automation needs a crash-recovery journal,
  atomic note replacement, operation idempotency, and leases/heartbeats first.
- Existing queue deduplication uses JSON text matching and is not sufficient for
  million-item ingestion; production should use explicit idempotency keys and
  unique constraints.
- Never load 1.5 TB into model context or one local filesystem.
- Use paginated connector cursors and bounded queues.
- Default concurrency per source must respect provider throttling.
- SQLite is appropriate for a single-host pilot; production can retain the JSONL
  contract while moving catalog/event tables to PostgreSQL.
- Derived wiki pages may be Git-versioned; original binaries and credentials may not.
- Backups must include catalog DB, manifests, wiki, connector cursor state, and
  approval/rollback ledgers—not OAuth tokens in Git.

## Current CLI

From `projects/synapse/server`:

```bash
uv run python -m synapse.catalog.cli inventory-local /path/to/pilot \
  --catalog ./data/document-catalog.db \
  --wiki-id enterprise-documents \
  --hash-mode none \
  --manifest ./data/pilot-manifest.jsonl \
  --wiki-path ./data/wikis/enterprise-documents/vault \
  --domain "Enterprise documents"
```

Use `quick` only after the metadata pass, and `full` only for bounded candidate
sets. The command always reports `"mutated_sources": false`.
Catalog, manifest, and wiki output paths must be outside the inventoried source
root so generated state can never be mistaken for source material. Catalog
construction is lazy, so the direct Python API performs this validation before
creating SQLite state. Catalog refreshes manage only the marked raw-source
section of `index.md`; curated entity, concept, comparison, and query navigation
is preserved.

## Acceptance metrics

- Source count reconciliation: 100% for each completed scope.
- Source mutation during phases 1–5: zero.
- Stable ID repeat rate: 100% for unchanged provider item IDs.
- Manifest determinism: same catalog state emits the same ordered records.
- Extraction coverage and error rate reported by type.
- Rename proposal acceptance/rejection measured by class and confidence.
- Wiki lint: zero broken links, zero unindexed derived pages, all tags governed.
- Every mutation batch: exact read-back plus tested rollback artifact.
