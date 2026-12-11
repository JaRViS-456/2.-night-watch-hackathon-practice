# Night Watch

Clean-room FastAPI service for the Night Watch mock hackathon. It takes one event per `POST /decide` request and returns the result synchronously. `GET /health` reports readiness. SQLite stores each session’s progress, banking state, event history, and original response bodies.

## Local verification

From the repository root on Windows, use the approved workspace-local Python by absolute path. The domain suite and replay client use only the standard library.

```powershell
$Python = Join-Path (Get-Location).Path '.runtime\python\python.exe'
& $Python -m unittest discover -s tests -p test_domain.py -v
& $Python -m pytest
& $Python -m uvicorn night_watch.main:app --host 127.0.0.1 --port 8000 --workers 1
```

Pytest and Uvicorn require the dependencies in requirements-dev.txt. Once the HTTP process is available, run the supplied fixture in a second terminal with the same Python path.

```powershell
$Python = Join-Path (Get-Location).Path '.runtime\python\python.exe'
& $Python scripts/smoke.py http://127.0.0.1:8000
```

## Vercel with Neon PostgreSQL

Vercel loads `night_watch.main:app` through `pyproject.toml`. The production settings are `NIGHT_WATCH_BACKEND=postgres` and `DATABASE_URL` with the pooled Neon URL. Before starting a deployment, apply `night_watch/postgres_schema.sql` once to an empty database using the direct Neon connection. Store the URLs in environment variables. For example, with a direct URL already configured in the environment, run:

```powershell
psql $env:DIRECT_DATABASE_URL -v ON_ERROR_STOP=1 --single-transaction -f night_watch/postgres_schema.sql
```

SQLite remains the default for local use. To verify Neon pooling, set `NIGHT_WATCH_TEST_POSTGRES_DSN` to the pooled endpoint for a separate test database. Each test creates its own schema, selects it inside each transaction, and drops it during cleanup.

```powershell
& $Python -m unittest discover -s tests -p test_postgres.py -v
& $Python -m pytest
```

PostgreSQL measures gap eligibility from the database timestamp recorded when the pending delivery is inserted after validation under the session lock. A request that reaches FastAPI before a gap expires can be stale if that insertion occurs after the deadline. An identical retry keeps the original timestamp. When every waiting invocation disappears, a later request waiting for a decision in the same session can resume pending work. A timed-out invocation returns HTTP 503 when it can still respond. An in-flight database transaction may finish and its result will be available on retry.

Run the HTTPS replay client against the preview and repeat with the same session ID after a restart or redeploy. Measure cold starts, Neon wake-up, gap waits, and concurrent requests against the eight-second response limit.

## Single-process HTTPS deployment with SQLite

The default database is `data/night-watch.sqlite3`. Set `NIGHT_WATCH_DB` to a file on a persistent writable volume in production. Run one worker and one replica because pending gap requests are coordinated in that process. The database stores state changes and their original responses in the same transaction.

On a Docker host with a DNS name pointing to it and inbound ports 80 and 443, set `NIGHT_WATCH_DOMAIN` to that hostname and run `docker compose up -d --build`. The `database` volume stores SQLite data. The separate Caddy volume preserves certificate state. [Caddy automatic HTTPS](https://caddyserver.com/docs/automatic-https) · [Docker volumes](https://docs.docker.com/engine/storage/volumes/)

For a managed host, Render can supply public HTTPS and a persistent disk on a single Docker web service. Set the service port to 8000, configure /health as the health check, and attach a writable disk at /var/lib/night-watch. Render briefly stops a disk-backed service on redeploy. [Render web services](https://render.com/docs/web-services) · [Render persistent disks](https://render.com/docs/disks) · [Render health checks](https://render.com/docs/health-checks)

Railway can use the same Dockerfile with one instance, an attached volume, a public HTTPS domain, and a /health deployment check. Configure its port as 8000 and verify that the Docker image's service UID can write to the mounted path. [Railway volumes](https://docs.railway.com/volumes/reference) · [Railway public networking](https://docs.railway.com/networking/public-networking) · [Railway health checks](https://docs.railway.com/deployments/healthchecks)

Verify from outside the host with a unique smoke-test session ID. Restart the API service, then run the replay-only command with the same ID to confirm SQLite persistence.

```powershell
& $Python scripts/smoke.py https://YOUR_HOST --session smoke-unique-id
& $Python scripts/smoke.py https://YOUR_HOST --session smoke-unique-id --replay-only
```

## Specification assumptions

- When multiple rules match, choose `DECLINE`, then `HOLD`, then `APPROVE` by severity. List distinct non-`NONE` reasons in evaluation order, or `NONE` if the list would be empty. The PDFs define evaluation order and stopping but leave final aggregation unspecified.
- Compare duplicate payloads as structurally validated JSON. Ignore object key order and fields outside that event’s schema. Preserve explicit null versus omitted optional fields.
- A missing sequence’s timer uses the first valid higher request’s monotonic arrival. On expiry advance to the lowest sequence already waiting at the deadline. Persist the advanced cursor and keep prior responses available after `SESSION_END`.
- Treat a verdict for a future or missing sequence as ACK with no effect. A cash-out request has no `device_id` in the published event schema, so it cannot match a device-scoped feature under the missing-key rules.
- Compile free wording using a deterministic phrase registry. Rule prose whose meaning the parser cannot reconstruct returns the specified `422` with fallback behavior. The organizer’s private wording corpus was unavailable for coverage testing.

See [STATUS.md](STATUS.md) for current verification and release status.
