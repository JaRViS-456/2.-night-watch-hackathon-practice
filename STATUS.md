# Mock release status

- Build, tests, and deployment cutoff is **2026-12-11 22:10:48 Dhaka time (UTC+06:00)**.
- Final review and submission run from **22:10:48 to 22:30:48**. Absolute deadline is **22:30:48**.

## Implemented backend

- FastAPI health and decision routes, Pydantic event validation, and challenge response and error formats.
- Per-session sequencing, bounded gap waits, and SQLite transactions that persist the ledger, sequence cursor, event history, and original reply. Requests that arrive after a gap deadline cannot displace events already waiting when it expired. Existing databases recover the last timestamp from stored history if their session state lacks it.
- Opening balances, credits and debits, internal transfers, hold capacity by Dhaka hour, capture and release, freezes, and session-scoped analyst fraud findings.
- Deterministic spoken-rule compilation, priority and stop behavior, atomic ruleset replacement and failure fallback, strict typed comparisons, and the published historical feature registry. History is read only when a rule needs it.
- Docker and Caddy packaging with persistent SQLite storage and a dependency-free HTTP Night 0 replay client.
- Vercel configuration and an explicitly selected Neon backend. PostgreSQL stores durable delivery receipts and serializes admission and ledger updates within each session. SQLite remains the local default.

## Verified locally

- All application, test, and smoke-script Python files pass compilation with the approved workspace-local Python 3.13.5.
- All 14 standard-library domain tests passed. They cover the seven exact Night 0 responses, reversed delivery, replay from reopened SQLite, payload conflicts, deadline races, late events, legacy timestamps, rejected events, transaction rollback and retry, concurrent nights, holds, verdicts, freeze precedence, typed operators, spoken groups, and the feature table.
- The standard-library HTTP client passed health, Night 0 delivery, and SQLite reopen replay against a local test server wired to the sequencer and bank engine.

## Unverified

- The FastAPI and HTTPX pytest suite, including request validation and live FastAPI behavior. The workspace interpreter lacks `fastapi`, `pydantic`, `uvicorn`, `httpx`, and `pytest`. The full suite remains the backend completion gate.
- Coverage of unseen free-form rule wording. The reference PDFs specify priority, matching, stopping, and freeze behavior. The existing multi-match severity and reason aggregation convention is documented in [README.md](README.md#specification-assumptions).
- Container startup, volume permissions, and a public HTTPS fixture replay. The local HTTP test server uses a standard-library adapter.
- Frontend preparation is gated on a passing backend suite.

## Deployment blockers

- No separate authorized repository or HTTPS host is configured. There is no Docker or Podman CLI available in the current shell.
- The SQLite deployment path needs one API instance and one Uvicorn worker, with a persistent directory writable by the API service.
- The chosen Vercel and Neon path still needs a separate integration database, a schema migration, and successful PostgreSQL integration and preview timing tests. Setup notes are in [README.md](README.md#vercel-with-neon-postgresql).
