from contextlib import contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3

from .banking import apply_event, start_session, validate_accounts
from .contracts import ApiError, Reply


def encode(value: object, *, sorted_keys: bool = False) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=sorted_keys)


@dataclass(frozen=True)
class Admission:
    next_seq: int
    gap_ms: int
    reply: Reply | None = None


class SQLiteStore:
    def __init__(self, path: str):
        self.path = path

    @contextmanager
    def connection(self):
        connection = sqlite3.connect(self.path, timeout=4)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    next_seq TEXT NOT NULL,
                    state TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    ordinal INTEGER PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    seq TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    status INTEGER NOT NULL,
                    response TEXT NOT NULL,
                    UNIQUE (session_id, seq)
                );
                CREATE INDEX IF NOT EXISTS events_session_history ON events(session_id, ordinal);
            """)

    def admit(self, event: dict, payload: str) -> Admission:
        with self.connection() as conn:
            next_seq, state = self._load_session(conn, event["session_id"])
            return self._admit(conn, event, payload, next_seq, state)

    def _load_session(self, conn, session_id: str) -> tuple[int, dict | None]:
        session = conn.execute("SELECT next_seq, state FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if session is None:
            return 1, None
        next_seq, raw_state = session
        return int(next_seq), json.loads(raw_state)

    def _admit(self, conn, event: dict, payload: str, next_seq: int, state: dict | None) -> Admission:
        session_id, seq = event["session_id"], event["seq"]
        if state is None:
            if event["type"] != "SESSION_START":
                raise ApiError("UNKNOWN_SESSION")
            if seq != 1:
                raise ApiError("INVALID_FIELD")
            return Admission(next_seq, event["config"]["gap_timeout_ms"])

        gap_ms = state["gap_timeout_ms"]
        existing = conn.execute(
            "SELECT payload, status, response FROM events WHERE session_id = ? AND seq = ?",
            (session_id, str(seq)),
        ).fetchone()
        if existing is not None:
            if existing[0] != payload:
                raise ApiError("PAYLOAD_MISMATCH", 409)
            return Admission(next_seq, gap_ms, Reply(existing[1], json.loads(existing[2])))
        if seq < next_seq:
            raise ApiError("STALE_SEQ", 409)
        if event["type"] == "SESSION_START":
            raise ApiError("INVALID_FIELD")
        last_ts = state.get("last_ts")
        if last_ts is None:
            last = conn.execute(
                "SELECT payload FROM events WHERE session_id = ? ORDER BY ordinal DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            last_ts = json.loads(last[0])["ts"] if last else None
        if last_ts is not None and event["ts"] <= last_ts:
            raise ApiError("INVALID_FIELD")
        validate_accounts(event, state)
        return Admission(next_seq, gap_ms)

    def commit(self, event: dict, payload: str) -> Reply:
        session_id, seq = event["session_id"], event["seq"]
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            next_seq, state = self._load_session(conn, session_id)
            admission = self._admit(conn, event, payload, next_seq, state)
            if admission.reply is not None:
                return admission.reply
            if state is None:
                state, reply = start_session(event)
                conn.execute("INSERT INTO sessions VALUES (?, ?, ?)", (session_id, str(seq + 1), encode(state)))
            else:
                def history():
                    rows = conn.execute(
                        "SELECT payload FROM events WHERE session_id = ? ORDER BY ordinal", (session_id,),
                    )
                    return [json.loads(row[0]) for row in rows]

                def previous(ref_seq: int):
                    row = conn.execute(
                        "SELECT payload FROM events WHERE session_id = ? AND seq = ?", (session_id, str(ref_seq)),
                    ).fetchone()
                    return json.loads(row[0]) if row else None

                reply = apply_event(state, event, history, previous)
                state["last_ts"] = event["ts"]
                conn.execute("UPDATE sessions SET next_seq = ?, state = ? WHERE id = ?",
                             (str(seq + 1), encode(state), session_id))
            conn.execute(
                "INSERT INTO events (session_id, seq, event_type, payload, status, response) VALUES (?, ?, ?, ?, ?, ?)",
                (session_id, str(seq), event["type"], payload, reply.status, encode(reply.body)),
            )
        return reply
