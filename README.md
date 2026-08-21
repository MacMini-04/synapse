# Synapse

Synapse is a multi-wiki associative memory server. Markdown notes are neurons,
wikilinks and learned relationships are synapses, and recall uses spreading
activation across isolated wiki clusters.

## Storage contract

Synapse is the system of record for **derived organizational knowledge**:
curated Markdown pages, relationships, contradictions, source citations, and
approved cross-wiki bridges. Its SQLite graph is a rebuildable index of those
vaults, not the sole copy of the knowledge.

Original company documents remain authoritative in their source systems.
Synapse stores immutable provenance observations and reviewable source pointers;
it does not turn SharePoint, OneDrive, or another company repository into an
uncontrolled duplicate corpus. Wiki clusters are isolated by default, and
cross-company knowledge is shared only through explicit bridges.

## Enterprise document librarian

The repository now includes a source-preserving catalog foundation for large
document estates:

- stable document-ID minting;
- resumable SQLite inventory;
- durable immutable source-observation history;
- metadata, quick-fingerprint, and full SHA-256 modes;
- duplicate grouping;
- audited rename proposals with no mutation path;
- deterministic JSONL manifests;
- Karpathy-style wiki schema, index, log, and immutable source cards.

See [Enterprise Document Librarian](projects/synapse/docs/enterprise-document-librarian.md)
for architecture, schema, 1.5 TB rollout phases, SharePoint boundaries, safety
gates, and operating commands.

## Server

```bash
cd projects/synapse/server
uv run --extra dev pytest -q
uv run synapse --config config.yaml
```

Read-only local catalog pilot:

```bash
uv run synapse-catalog inventory-local /path/to/pilot \
  --catalog ./data/document-catalog.db \
  --wiki-id enterprise-documents \
  --hash-mode none \
  --manifest ./data/pilot-manifest.jsonl \
  --wiki-path ./data/wikis/enterprise-documents/vault
```

The catalog command never moves or renames source files.
