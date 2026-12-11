CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    next_seq NUMERIC NOT NULL CHECK (next_seq >= 2 AND next_seq = trunc(next_seq)),
    state JSONB NOT NULL
);

CREATE TABLE deliveries (
    receipt BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    seq NUMERIC NOT NULL CHECK (seq >= 1 AND seq = trunc(seq)),
    payload TEXT NOT NULL,
    admitted_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    outcome TEXT NOT NULL CHECK (outcome IN ('pending', 'committed', 'rejected')),
    status INTEGER,
    response TEXT,
    CHECK (
        (outcome = 'pending' AND status IS NULL AND response IS NULL)
        OR (outcome <> 'pending' AND status IS NOT NULL AND response IS NOT NULL)
    )
);

CREATE UNIQUE INDEX deliveries_active_sequence
    ON deliveries (session_id, seq) WHERE outcome IN ('pending', 'committed');

CREATE INDEX deliveries_pending_arrival
    ON deliveries (session_id, admitted_at, seq) WHERE outcome = 'pending';

CREATE INDEX deliveries_committed_history
    ON deliveries (session_id, seq) WHERE outcome = 'committed';
