# Synapse Centralized Knowledge and Desktop Architecture

## Architecture decision: agent-first, wiki optional

The first release is agent-first. Its working system is the evidence catalog, extracted-content
store, retrieval indexes, MemPalace, relationship ledger, and cited A2A knowledge agent.
Markdown wiki pages are not required for ingestion, retrieval, filing, or action execution.

Stable synthesized knowledge is represented as a **knowledge product**: a versioned query,
dossier, project brief, timeline, comparison, or policy view backed by evidence IDs. The app
renders these products directly from structured state. A user may ask the agent to materialize
or export a knowledge product as Markdown/PDF, but that export is a derived artifact rather
than the source of truth.

Do not maintain a live wiki inside OneDrive by default. That would duplicate source material,
create recursive synchronization and rename problems, and make generated files appear
co-authoritative with originals. If a user or manager wants a browsable OneDrive package,
Synapse publishes explicit snapshots under a visible `Synapse Knowledge` folder. Each export
is labeled as generated, includes its generation time and evidence links, and is replaced only
through a new reviewed publication task.

A Karpathy-style wiki remains one optional materialized presentation format for stable,
high-value knowledge. It is not the core database and is not generated for every email or file.

## Product boundary

Synapse is a provenance-backed organizational knowledge system. It is not merely an
assistant-memory feature. It inventories authoritative files and email, mints stable
source identities and immutable observations, compiles a maintained Karpathy-style wiki,
and combines that curated knowledge with MemPalace's verbatim retrieval.

An AI tool uses Synapse to retrieve definitive organizational information outside the
model's own memory. Responses must preserve citations to authoritative sources and must
not present model memory as organizational fact.

## Deployment topology

### `huntms-01` centralized server

`huntms-01` owns all durable and computational state:

- Microsoft account records and delegated Graph token caches;
- per-user OneDrive and Outlook delta cursors;
- immutable source observations and provenance ledgers;
- original-content extraction artifacts allowed by the source policy;
- per-user Synapse wiki vaults and graph indexes;
- per-user librarian queues and curation state;
- per-user MemPalace stores and read-only retrieval processes;
- local model inference and unified-recall ranking.

Every record and operation is scoped by the immutable Microsoft provider subject. Email
addresses and display names are mutable metadata, not identity keys. No user receives an
implicit bridge into another user's knowledge.

### Desktop application

The Windows desktop app is the user's authenticated interface. macOS remains a supported
development client.

The app:

1. signs the user in with Microsoft;
2. causes the server to create or resolve the corresponding Synapse account;
3. authorizes the server's read-only OneDrive and Outlook ingestion for that user;
4. displays ingestion, librarian, wiki, provenance, and recall state;
5. manages that user's keys and connection settings for the OpenAI-compatible knowledge API.

The desktop app does not contain a second knowledge database and is not the durable
server. It keeps only bounded session/pairing state in the platform credential store.

## Hermes and external-agent usage

Hermes and other AI software use the OpenAI-compatible endpoint to communicate with the
user's Synapse knowledge agent whenever they need definitive information. They do not query
Synapse databases, MemPalace, Graph, or wiki files directly.

A client sends a normal chat-completions request to `synapse-knowledge` using a user-issued API
key. The compatibility adapter converts the latest user message into an authenticated A2A
`ask` task for that same user's knowledge agent. The agent searches its unified evidence,
MemPalace, and wiki, then returns an answer and citations through A2A artifacts; the adapter
renders those as an OpenAI-compatible completion.

Hermes should prefer this endpoint over its own conversational memory for organizational or
user-knowledge questions. It must inspect the returned citations before treating the answer as
definitive. Missing, stale, or conflicting evidence is reported rather than filled from model
memory. Hermes may use separate action-scoped API credentials to request `file`, `maintain`, or
`locate` tasks, but a read-only knowledge key can only ask for information.

## Agent API boundary

AI tools call an authenticated OpenAI-compatible HTTP API on `huntms-01`; users do not
configure an MCP server. The desktop app creates, displays once, rotates, and revokes the
user's API keys. Only salted key hashes are stored on the server.

The API resolves every request to the API key's Microsoft-backed Synapse account. A client
cannot select or override another user ID. The initial compatibility surface is:

- `GET /v1/models`, advertising a knowledge model such as `synapse-knowledge`;
- `POST /v1/chat/completions`, accepting standard OpenAI chat messages and returning a
  source-grounded answer;
- optional streaming using OpenAI-compatible server-sent events.

The response includes normal OpenAI-compatible message content plus stable citation metadata
for Outlook messages, OneDrive files, Synapse pages, and MemPalace drawers. The textual answer
also contains readable source markers so clients that discard extension fields still show
where the information came from.

MemPalace's MCP process remains an internal, read-only server-side dependency. It is never a
user-facing integration surface.

The API never returns Microsoft refresh tokens, raw server credentials, or another user's
source material. Source-system mutation is outside the initial API.

## Per-user knowledge agent and A2A interface

Each account has a persistent knowledge-agent identity powered by the local model. The agent
is the conversational owner of that user's knowledge space; the React chat UI and other
agents communicate with it as an A2A peer rather than invoking database or filesystem
operations directly.

Its user-scoped harness contains versioned text artifacts similar to Hermes:

- `SOUL.md`: stable voice, principles, epistemic rules, and citation behavior;
- `USER.md`: sourced, confidence-labeled knowledge about the person and their preferences;
- `AGENT.md`: permitted capabilities and explicit prohibitions;
- `SCHEMA.md`: wiki/palace organization and filing policy;
- `LOG.md`: append-only material agent decisions and maintenance activity.

`SOUL.md` controls personality and is user-editable; ordinary conversation does not silently
rewrite it. The agent may propose or apply updates to `USER.md` and the maintained wiki as it
learns, but every durable fact must retain its origin (conversation, Outlook, OneDrive, or
explicit user correction), timestamp, and confidence. Source-backed organizational claims
remain separate from conversational impressions.

The agent has no general-purpose Hermes-style tool runtime. It can perform only bounded
knowledge capabilities implemented by the Synapse kernel:

- **ask:** retrieve and answer from the unified evidence, palace, and wiki;
- **file:** resolve a OneDrive item/email or accepted content, mint its evidence identity,
  file its verbatim representation, and enqueue semantic curation;
- **maintain:** create or revise a user-owned knowledge-product specification;
- **locate:** show the authoritative OneDrive/Outlook location and every related wiki page,
  MemPalace wing/room/drawer, and evidence observation.

The primary agent protocol is A2A with an authenticated per-user Agent Card and message/task
lifecycle. `message/send` requests produce artifacts containing answers, citations, filing
receipts, or location maps. The OpenAI-compatible API is a compatibility adapter over the
same A2A knowledge agent—not a separate model or retrieval path.

When a user pastes or copies a OneDrive path or sharing URL, the server resolves it to the
stable Graph drive/item identity before acting. A successful locate/file response shows both
the authoritative Microsoft location and the derived placement in the wiki and MemPalace.
The derived placement never replaces or moves the original file.

## Unified first-class memory model

MemPalace and the Karpathy-style wiki are two first-class representations inside one
per-user knowledge space—not a primary wiki with an optional MemPalace search bolted on.

- **Evidence layer:** immutable Outlook/OneDrive source occurrences and version observations.
- **Episodic layer (MemPalace):** verbatim messages, extracted passages, conversations, and
  temporal context organized into user-owned wings, rooms, and drawers.
- **Semantic layer (Karpathy wiki):** maintained entities, projects, concepts, decisions,
  comparisons, contradictions, and high-value synthesized queries.

A single ingestion event mints one stable evidence identity, files the lossless/verbatim
representation into MemPalace, and queues librarians to compile or update the semantic wiki.
Wiki claims cite evidence observations and may reference related MemPalace drawers; drawer
metadata carries the same evidence and entity identifiers. Neither representation is treated
as a lossy cache of the other.

Recall is one pipeline over the unified knowledge space. It retrieves episodic and semantic
candidates, resolves their shared identities, fuses ranks, preserves both representations,
and produces one cited answer. Equivalent hits may be grouped for presentation but their
content and provenance remain independently recoverable. Retrieval feedback and maintenance
jobs are recorded against the shared evidence/entity identities rather than creating two
unrelated learning systems.

## Knowledge lifecycle

1. **Observe:** enumerate OneDrive files, Outlook messages, and attachments using stable
   Microsoft IDs and delta cursors without mutating Microsoft data.
2. **Mint:** create a stable source occurrence, immutable version observation, and
   reviewable provenance card.
3. **Extract:** derive bounded local text/OCR artifacts while retaining source identity,
   extraction method, and coverage.
4. **Curate:** immediately enqueue local librarians to update entities, concepts,
   comparisons, queries, links, confidence, and contradictions.
5. **Maintain:** process later provider versions as new observations; update compiled
   knowledge without rewriting historical evidence.
6. **Recall:** search the user's Synapse wiki and MemPalace, fuse ranks without comparing
   incompatible native scores, and preserve both curated and verbatim provenance.
7. **Answer:** local models synthesize an answer grounded in retrieved evidence. When
   evidence is absent or conflicting, the answer must say so.

## Initial Microsoft connection

The single Microsoft account connection requests:

- `User.Read` for immutable account resolution;
- `Mail.Read` for Outlook email and attachments;
- `Files.ReadWrite` for OneDrive ingestion and future agent-executed organization;
- `offline_access` for background synchronization on `huntms-01`.

The first implemented workflows ingest and curate Outlook and OneDrive. SharePoint is outside
the first release. Move, rename, folder creation, and other OneDrive actions become available
only through the separately scoped Synapse action policy described below, even though the
Microsoft connection already carries `Files.ReadWrite`. Sending or deleting mail remains
outside scope.

## Future OneDrive action capability

The single Microsoft login grants the permissions needed for both knowledge ingestion and
bounded OneDrive organization: `User.Read`, `Mail.Read`, `Files.ReadWrite`, and
`offline_access`. Synapse still defaults to retrieval and curation; possession of the Microsoft
token does not bypass the agent's action policy, preview, confirmation, API-key scope, or
standing-rule checks.

Natural-language requests from the user—or authenticated requests from Hermes or another
agent using a user-issued, write-capable API key—become reviewable action plans. Before each
write, Synapse presents the exact source item, current location/version, proposed destination,
collision and permission checks, and rollback operation. Execution requires explicit user
confirmation unless the action matches a user-created standing rule with an equally explicit
scope.

Every write must:

1. bind to the stable Graph drive/item ID and current eTag immediately before mutation;
2. fail closed on version drift, ambiguous identity, permission change, legal hold, or name
   collision;
3. record the requester, authorizing user/rule, before and after locations, and rollback data;
4. execute the smallest bounded operation;
5. read back the exact Microsoft item and verify its ID, name, parent, eTag, permissions, and
   available `lastModifiedBy.application` attribution;
6. write a human-readable, immutable receipt into the user's visible OneDrive
   `Synapse Activity` folder containing the Synapse application identity, action ID, requester,
   authorization, before/after locations, timestamps, source links, and verification result;
7. read back and verify that receipt;
8. update evidence/wiki/palace placement only after both the Microsoft item and receipt
   read-backs succeed.

The receipt is the reliable attribution surface for personal OneDrive, where Graph's
`itemActivity` API is not available and native activity views might represent a delegated
operation as the signed-in user. Synapse does not alter business filenames merely to add its
name.

API keys are separately scoped for read, plan, approve, and execute. A knowledge-query key
cannot mutate OneDrive. Standing rules are versioned, revocable, user-owned, and constrained
by source/destination folders, action types, and optional limits; they are not broad permission
for the agent to reorganize the drive.

## Custom knowledge products

Centralized ingestion is the substrate, not a fixed taxonomy. A user may request a maintained
wiki for a particular purpose—for example, “build a wiki for the deals I am working on from
my inbox.” Synapse represents that request as an auditable, user-owned knowledge-product
specification containing:

- the owning Microsoft subject and destination wiki ID;
- bounded source selectors such as mailbox folders, participants, date ranges, and OneDrive
  roots;
- the desired entities, concepts, comparisons, dashboards, and update cadence;
- provenance, confidence, contradiction, and retention rules;
- creation status, librarian runs, errors, and revision history.

A control-plane agent may translate natural-language requests into these specifications and
enqueue their librarian work. It must call authenticated Synapse APIs rather than writing
arbitrary files directly, and the server must derive the destination account from the
requester's authenticated identity. The resulting wiki always lives under that account's
server-side storage root.

The desktop app is the initial request channel. Teams may become an additional request
channel later, but no Teams identity, tenant, or communication automation is selected yet.
A future Teams adapter must map the immutable Teams/Graph sender identity to the same
Synapse account and must never accept a user-supplied destination account ID.

## Required isolation invariants

- Microsoft provider subject is the account boundary.
- Every source ID includes the user/knowledge-cluster namespace.
- Token caches, cursors, catalogs, vaults, graphs, librarian queues, MemPalace paths, and
  recall caches are physically or cryptographically user-scoped.
- The server derives user scope from authenticated session state, never from an arbitrary
  request parameter.
- Every knowledge API key maps to exactly one signed-in account and cannot override user scope.
- Similar Synapse and MemPalace hits may be grouped but never destructively deduplicated.
- Definitive claims require source provenance; model memory alone is not evidence.
