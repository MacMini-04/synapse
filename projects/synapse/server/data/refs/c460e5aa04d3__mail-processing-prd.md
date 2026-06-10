# Mail Processing Automation
## Product Requirements Document (PRD)

**Version:** 0.3 — Implementation-agnostic
**Status:** Draft
**Context:** Submodule within the Huntington upstream ERP system.

---

## Overview

An automated system that receives incoming scans of physical mail, understands what each piece is, files it where it belongs, records everything in a permanent log, and surfaces that log to staff through a dashboard inside the Huntington ERP.

This document describes **what the system must do**, not how it should be built. Tooling and vendor choices live in a separate implementation plan.

---

## Goals

- Eliminate manual sorting of scanned physical mail.
- File every mail piece in all the right destinations under the correct names.
- Maintain a permanent, searchable archive of every piece of mail ever received.
- Give staff a real-time view of what mail came in and what was done with it.
- Operate with the minimum privileges necessary at every step; never destroy source material.

---

## Phase 1 — MVP (Ingestion, Understanding, Visibility)

### 1. Mail Ingestion

- The system continuously monitors a single inbound source for new mail scans (PDF).
- When a new scan arrives, the system picks it up automatically — no human trigger required.
- The original file is preserved and uploaded to durable, access-controlled storage. A retrievable link to that stored copy is produced.

### 2. Document Understanding

- Each PDF is analyzed and three things are extracted:
  - **Sender** — who the mail is from.
  - **Summary** — a one-sentence description of what the mail is.
  - **Suggested filing destinations** — one or more proposed filing paths (e.g., `Accounting > Receipts`, `Regulatory > Renewals`).
- In Phase 1, suggestions are **advisory only** — nothing is filed automatically.
- The system must be able to associate each mail piece with one of the in-scope business entities (see below).

### 3. Mail Log (System of Record)

Every processed mail piece becomes one row in a central log. The log is the single source of truth for the dashboard and for any future ERP integration.

Each row captures at minimum:

| Field | Description |
|---|---|
| `id` | Unique identifier |
| `received_at` | When the mail was received |
| `entity` | Business entity (Kana, HOG, HOG 2, HFF, …) |
| `sender` | Who the mail is from |
| `summary` | One-sentence description |
| `suggested_destinations` | Proposed filing paths |
| `actual_destinations` | Confirmed filing paths (populated in Phase 2) |
| `archive_url` | Link to the stored copy of the PDF |
| `status` | Lifecycle state (e.g., `Received`, `Archived`, `Filed`) |
| `swept_to_processed` | Whether the original has been moved to its processed location (Phase 2) |
| `notes` | Free-form staff annotations |

Writes to the log must be **immediate** — no batching, no delay — so the dashboard reflects reality in near real time.

### 4. Web Dashboard

- A page inside the Huntington ERP displays a rolling ledger of all processed mail, newest first.
- Each entry shows: date/time received, sender, summary, suggested destinations, status, and a link to the archived PDF.
- Separate views per business entity (Kana, HOG, HOG 2, HFF, and others added later).
- Updates appear in real time as new mail is processed.
- Staff can add manual notes to any entry.

---

## Phase 2 — Automated Filing & Archive

### 5. Filing & Renaming

- After analysis, the system copies the PDF to **every** destination its analysis identified.
- Each copy is renamed to match the naming convention of the destination folder it lands in.
- A single document may be filed in multiple destinations simultaneously (e.g., the same renewal notice in both `Accounting > Receipts` and `Regulatory > Renewals`).
- The destinations actually written to are recorded back into the mail log on the same row that was created in Phase 1.

### 6. Archive Sweep

- Once a mail piece is filed, the original at the landing location is moved into a `Processed` subfolder at that same location.
- The corresponding log row is updated to reflect that the sweep has occurred and when.
- **Nothing is ever deleted — only moved.** This gives staff a permanent, searchable record.

---

## Data Flow Summary

1. A new mail scan arrives at the inbound source.
2. The system picks it up and stores a durable copy with a retrievable link.
3. The PDF is analyzed; sender, summary, and suggested destinations are extracted.
4. A new row is written to the mail log.
5. The dashboard reflects the new entry in real time.
6. **(Phase 2)** The system copies the PDF to each destination under the correct name.
7. **(Phase 2)** The original is moved to `Processed`, and the log row is updated with confirmed destinations and sweep status.

---

## Permissions & Security

- Privileges are scoped to the minimum required at each phase.
  - **Phase 1:** Read inbound mail, write to archive storage, write to the mail log. Nothing else.
  - **Phase 2:** Read from the landing location, write/move into approved destination folders, and move originals into `Processed`. No delete permissions, ever.
- Dashboard access is scoped per business entity — a user only sees mail for the entities they're authorized for.
- Remote administrative access to any machine involved in processing is enabled only during active development and disabled otherwise.

---

## Business Entities in Scope

- Kana
- HOG
- HOG 2
- HFF
- Additional entities to be added as needed.

---

## Open Items

- Define the folder taxonomy and naming convention for every destination per entity.
- Decide how filing routing decisions are made and reviewed (rule-based, judgment-based, or hybrid).
- Confirm the inbound source and provision a dedicated address/location for it.
- Provision archive storage with appropriate retention and access controls.
- Provision the mail log database and dashboard access credentials.
- Plan ERP submodule integration and merge strategy.

---

## Out of Scope

- Deletion of any source files.
- Direct agent access to the main shared mail folder on the network (deferred until Phase 2 with proper permissions).
- Full ERP integration beyond dashboard display.
- Any outbound mail or response automation.
