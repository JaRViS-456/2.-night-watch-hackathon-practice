import asyncio
from contextlib import asynccontextmanager
import json
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .contracts import ApiError
from .schemas import parse_event
from .sequencing import Sequencer
from .storage import SQLiteStore


def reject_json_constant(value: str):
    raise ValueError(f"Non-JSON constant: {value}")


def create_app(database_path: str | None = None) -> FastAPI:
    backend = "sqlite" if database_path is not None else os.getenv("NIGHT_WATCH_BACKEND", "sqlite")
    postgres = None
    if backend == "postgres":
        from .postgres_sequencing import PostgresSequencer, RETRYABLE_DB_ERRORS
        from .postgres_storage import PostgresStore

        dsn = os.getenv("DATABASE_URL")
        if not dsn:
            raise RuntimeError("DATABASE_URL is required for the PostgreSQL backend")
        postgres = PostgresStore(dsn)
        store = postgres
        sequencer = PostgresSequencer(postgres)
    elif backend == "sqlite":
        if os.getenv("VERCEL") == "1" and database_path is None:
            raise RuntimeError("Vercel requires NIGHT_WATCH_BACKEND=postgres")
        store = SQLiteStore(database_path or os.getenv("NIGHT_WATCH_DB", "data/night-watch.sqlite3"))
        sequencer = Sequencer(store)
    else:
        raise RuntimeError("NIGHT_WATCH_BACKEND must be sqlite or postgres")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            await asyncio.to_thread(store.initialize)
            yield
        finally:
            if postgres is not None:
                await asyncio.to_thread(postgres.close)

    app = FastAPI(title="Night Watch", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    async def health():
        if postgres is not None:
            try:
                await asyncio.to_thread(postgres.check_ready)
            except RETRYABLE_DB_ERRORS:
                return JSONResponse({"status": "unavailable"}, status_code=503)
        return {"status": "ok"}

    @app.post("/decide")
    async def decide(request: Request):
        try:
            payload = json.loads(await request.body(), parse_constant=reject_json_constant)
        except (ValueError, UnicodeError, RecursionError):
            return JSONResponse({"error": "MALFORMED_JSON"}, status_code=400)
        try:
            reply = await sequencer.submit(parse_event(payload))
        except ApiError as exc:
            reply = exc.reply
        return JSONResponse(reply.body, status_code=reply.status)

    return app


app = create_app()
