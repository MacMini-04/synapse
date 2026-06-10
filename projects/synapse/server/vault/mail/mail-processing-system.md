---
title: Mail Processing Automation System
tags: [mail, processing, erp, huntington, automation]
kind: note
---

# Mail Processing Automation System

Automated system receiving incoming physical mail scans, understanding content types, and filing to proper destinations.

## Core Principles
- **Minimum privileges**: Never destroy source material; operate with least required access
- **Permanent record**: Every piece maintains original file with retrievable link to storage

## Phase Stages
1. **Ingestion**: Continuous monitoring of inbound PDF scans, automatic pickup
2. **Understanding**: Extract sender identity, one-sentence summary, suggested filing destinations
3. **Filing**: Systematically copy to identified destination folders
4. **Archive Sweep**: Move originals to Processed subfolder without deletion

## Key Components
- **Mail Log**: Single source of truth, immediate writes no batching
- **Dashboard**: Real-time ledger view per business entity (Kana, HOG, HOG2, HFF)
- **ML Processing**: Embedding-based analysis for sender/summary extraction

## Business Context
Submodule within Huntington upstream ERP system; entities include Kana, HOG variants, HFF.

## Related
- [[concepts/mail-processing.md]] — Original concept note
- [[projects/project-ecosystem.md]] — Part of active project ecosystem
