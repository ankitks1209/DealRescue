# Release Provenance & Third-Party Attribution

## Snapshot Relationship
This directory is a clean, sanitized public hackathon submission snapshot derived from the feature-frozen, independently accepted DealRescue engineering repository checkpoint:

- **Public Submission Repository:** `https://github.com/ankitks1209/DealRescue`
- **Accepted Source Commit:** `edb03191095bd6df9c4166fb6159ce8de0ca6ba3` (`main`)
- **Automated Regression at Source Checkpoint:** `824/824` passing PostgreSQL 18.7 tests (`0` failures, `0` errors)
- **Independent Verification:** Stage 8C.5A Mode C re-acceptance verdict **`ACCEPT`** (`0` Category 1, `0` Category 2)
- **Publication Sanitization:**
  - Excluded `.git` history, private `.env.*` secrets, local PostgreSQL data/sockets (`.pgdata/`, `.pgrun/`), `.venv/`, `.local/` backups, internal AI agent workspaces/prompts, and raw historical debugging logs.
  - Replaced one local OS username string in a mocked superuser unit-test tuple (`recovery/tests/test_t5_restore_safety.py`) with a generic placeholder (`"pg_superuser"`).
  - Redacted an operator first name in `docs/evidence/q3_live_whatsapp_context.md` to `"retailer-admin"`, masked provider organization/agent/contact/schema UUIDs in public evidence documents, and replaced the live agent UUID test constant in three mocked-HTTP test files with a synthetic UUID (`00000000-0000-4000-8000-00000000a001`).
  - Preserved all application source code, migrations `0001`–`0026`, tests, fixtures, templates, and pinned dependencies intact.

## Authorship & Third-Party Components
- **Original Author:** Ankit Kumar Singh
- **Core Open-Source Dependencies (`requirements.txt`):**
  - **Django 5.2.20** — BSD-3-Clause License
  - **PostgreSQL 18.7** — The PostgreSQL License
  - **Psycopg 3.3.10** — GNU LGPL v3
  - **HTTPX 0.29.0 / httpcore / AnyIO / h11 / certifi / idna / sqlparse / typing_extensions** — BSD-3-Clause / MIT / MPL-2.0 / PSF licenses
- **External Platform:** Kipps.AI WhatsApp Agent & Contacts/CMS Developer APIs.
- **License:** MIT License (`Copyright (c) 2026 Ankit Kumar Singh`) — see **[LICENSE](../LICENSE)**. Third-party dependencies retain their respective licenses listed above.
