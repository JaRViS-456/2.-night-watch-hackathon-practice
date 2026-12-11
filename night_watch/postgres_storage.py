from contextlib import contextmanager
from dataclasses import dataclass
import json

from psycopg import IsolationLevel, sql
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from .banking import apply_event, start_session, validate_accounts
from .contracts import ApiError, Reply
from .storage import encode


@dataclass(frozen=True)
class Delivery:
    receipt: int
    reply: Reply | None = None


@dataclass(frozen=True)
class Progress:
    reply: Reply | None
    advanced: bool = False


class PostgresStore:
    def __init__(self, dsn: str, *, schema: str | None = None):
        def configure(conn):
            conn.isolation_level = IsolationLevel.READ_COMMITTED

        self._schema = sql.Identifier(schema) if schema is not None else None
        self.pool = ConnectionPool(
            dsn, min_size=0, max_size=4, timeout=1, open=False,
            kwargs={"prepare_threshold": None, "connect_timeout": 2},
            configure=configure,
        )

    @contextmanager
    def connection(self, *, timeout: float | None = None):
        with self.pool.connection(timeout=timeout) as conn:
            if self._schema is not None:
                # A pooled server connection can be reassigned after each transaction.
                # This first statement starts the same transaction as the caller's queries.
                conn.execute(sql.SQL("SET LOCAL search_path TO {}").format(self._schema))
            yield conn

    def initialize(self) -> None:
        self.pool.open()
        with self.connection(timeout=5) as conn:
            conn.execute("SELECT 1 FROM sessions LIMIT 0")
            conn.execute("SELECT 1 FROM deliveries LIMIT 0")

    def close(self) -> None:
        self.pool.close()

    def check_ready(self) -> None:
        with self.connection() as conn:
            conn.execute("SET LOCAL statement_timeout = '1000ms'")
            conn.execute("SELECT 1")

    @staticmethod
    def _lock(conn, session_id: str):
        conn.execute("SET LOCAL lock_timeout = '750ms'; SET LOCAL statement_timeout = '1500ms'")
        # The transaction lock also serializes SESSION_START before any session row exists.
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (session_id,))
        return conn.execute(
            "SELECT next_seq, state FROM sessions WHERE id = %s", (session_id,),
        ).fetchone()

    def admit(self, event: dict) -> Delivery:
        session_id, seq = event["session_id"], event["seq"]
        payload = encode(event, sorted_keys=True)
        with self.connection() as conn:
            session = self._lock(conn, session_id)
            if session is None:
                if event["type"] != "SESSION_START":
                    raise ApiError("UNKNOWN_SESSION")
                if seq != 1:
                    raise ApiError("INVALID_FIELD")
                state, reply = start_session(event)
                conn.execute("INSERT INTO sessions (id, next_seq, state) VALUES (%s, %s, %s)",
                             (session_id, seq + 1, Jsonb(state)))
                receipt = conn.execute(
                    """
                    INSERT INTO deliveries (session_id, seq, payload, outcome, status, response)
                    VALUES (%s, %s, %s, 'committed', %s, %s)
                    RETURNING receipt
                    """,
                    (session_id, seq, payload, reply.status, encode(reply.body)),
                ).fetchone()[0]
                return Delivery(receipt, reply)

            existing = conn.execute(
                """
                SELECT receipt, payload, status, response FROM deliveries
                WHERE session_id = %s AND seq = %s AND outcome IN ('pending', 'committed')
                """,
                (session_id, seq),
            ).fetchone()
            if existing is not None:
                receipt, original, status, response = existing
                if payload != original:
                    raise ApiError("PAYLOAD_MISMATCH", 409)
                return Delivery(receipt, stored_reply(status, response))

            next_seq, state = session
            self._validate(event, next_seq, state)
            receipt = conn.execute(
                """
                INSERT INTO deliveries (session_id, seq, payload, outcome)
                VALUES (%s, %s, %s, 'pending')
                RETURNING receipt
                """,
                (session_id, seq, payload),
            ).fetchone()[0]
            return Delivery(receipt)

    def advance(self, session_id: str, receipt: int) -> Progress:
        with self.connection() as conn:
            session = self._lock(conn, session_id)
            if session is None:
                raise ApiError("UNKNOWN_SESSION")
            reply = self._reply(conn, session_id, receipt)
            if reply is not None:
                return Progress(reply)

            next_seq, state = session
            candidate = conn.execute(
                """
                WITH gap AS (
                    SELECT min(admitted_at) + %s * interval '1 millisecond' AS deadline
                    FROM deliveries
                    WHERE session_id = %s AND seq > %s AND outcome = 'pending'
                )
                SELECT receipt, payload
                FROM deliveries CROSS JOIN gap
                WHERE session_id = %s AND outcome = 'pending'
                  AND (
                      (seq = %s AND (deadline IS NULL OR admitted_at <= deadline))
                      OR (seq > %s AND admitted_at <= deadline AND statement_timestamp() >= deadline)
                  )
                ORDER BY seq
                LIMIT 1
                """,
                (state["gap_timeout_ms"], session_id, next_seq, session_id, next_seq, next_seq),
            ).fetchone()
            if candidate is None:
                return Progress(None)

            self._commit_pending(conn, session_id, session, *candidate)
            return Progress(self._reply(conn, session_id, receipt), advanced=True)

    @staticmethod
    def _reply(conn, session_id: str, receipt: int) -> Reply | None:
        row = conn.execute(
            "SELECT status, response FROM deliveries WHERE session_id = %s AND receipt = %s",
            (session_id, receipt),
        ).fetchone()
        if row is None:
            raise RuntimeError("Missing admitted delivery")
        return stored_reply(*row)

    @staticmethod
    def _validate(event: dict, next_seq: int, state: dict) -> None:
        if event["seq"] < next_seq:
            raise ApiError("STALE_SEQ", 409)
        if event["type"] == "SESSION_START" or event["ts"] <= state["last_ts"]:
            raise ApiError("INVALID_FIELD")
        validate_accounts(event, state)

    def _commit_pending(self, conn, session_id: str, session: tuple, receipt: int, payload: str) -> None:
        next_seq, state = session
        event = json.loads(payload)
        try:
            self._validate(event, next_seq, state)
        except ApiError as exc:
            self._finish(conn, receipt, "rejected", exc.reply)
            return

        def history():
            rows = conn.execute(
                """
                SELECT payload FROM deliveries
                WHERE session_id = %s AND outcome = 'committed' ORDER BY seq
                """,
                (session_id,),
            )
            return [json.loads(row[0]) for row in rows]

        def previous(ref_seq: int):
            row = conn.execute(
                """
                SELECT payload FROM deliveries
                WHERE session_id = %s AND seq = %s AND outcome = 'committed'
                """,
                (session_id, ref_seq),
            ).fetchone()
            return json.loads(row[0]) if row else None

        reply = apply_event(state, event, history, previous)
        state["last_ts"] = event["ts"]
        conn.execute("UPDATE sessions SET next_seq = %s, state = %s WHERE id = %s",
                     (event["seq"] + 1, Jsonb(state), session_id))
        self._finish(conn, receipt, "committed", reply)
        conn.execute(
            """
            UPDATE deliveries SET outcome = 'rejected', status = 409, response = %s
            WHERE session_id = %s AND seq < %s AND outcome = 'pending'
            """,
            (encode({"error": "STALE_SEQ"}), session_id, event["seq"]),
        )

    @staticmethod
    def _finish(conn, receipt: int, outcome: str, reply: Reply) -> None:
        conn.execute(
            "UPDATE deliveries SET outcome = %s, status = %s, response = %s WHERE receipt = %s AND outcome = 'pending'",
            (outcome, reply.status, encode(reply.body), receipt),
        )


def stored_reply(status: int | None, response: str | None) -> Reply | None:
    return Reply(status, json.loads(response)) if status is not None else None
