# Repository Guidelines

## Challenge Scope and Clean Room

This repository is a clean-room implementation of the Night Watch fraud-detection API hackathon challenge. Use the official Problem Statement and Rule Language specification as the source of truth for API behavior, rule semantics, and state transitions. Do not invent challenge requirements. Never inspect or copy source code from the previous night-watch project. Never hardcode Night 0 fixture outputs.

## Architecture and API

Build a modular monolith in Python with FastAPI. Keep HTTP handlers, rule compilation and evaluation, and persistence in separate modules within one backend. Use Pydantic for request validation and SQLite for persistence.

The required public endpoints are `GET /health` and `POST /decide`. Implement deterministic rule compilation and evaluation. Do not depend on external AI APIs at runtime.

## Correctness and Testing

Prioritize event sequencing, idempotency for duplicate events, session isolation, historical features, ledger operations, holds, freezes, and analyst verdicts. Derive expected behavior from the official specifications.

Use pytest and HTTPX for automated testing. Cover both public endpoints and add regression tests for the stateful behaviors above. Run `python -m pytest` from the repository root. **Tests must be run and pass before considering a feature complete.**

## Secrets and Configuration

Keep secrets in environment variables. Never commit credentials.
