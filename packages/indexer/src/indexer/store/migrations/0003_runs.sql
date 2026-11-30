-- Reversible: no (forward only; later changes are new migrations).
-- Stage 1-A runs and conversations (contract 7.8, 8.1, 8.6, 10.3; plan F-03 runs.*, F-09).
-- Ledger, tool results, answers and turns are contract-shaped JSON until their contract types land.
CREATE SCHEMA IF NOT EXISTS {runs};

CREATE TABLE {runs}.runs (
    run_id text PRIMARY KEY,
    conversation_id text,
    request jsonb NOT NULL,
    snapshot_id text NOT NULL,
    status text NOT NULL,
    stop_reason text,
    limits jsonb NOT NULL,
    usage jsonb NOT NULL,
    model_usages jsonb NOT NULL,
    cancel_requested jsonb,
    contract_version text NOT NULL,
    started_at timestamptz NOT NULL,
    finished_at timestamptz,
    ledger jsonb,
    ledger_state_version integer NOT NULL DEFAULT 0,
    answer jsonb,
    lease_owner text,
    lease_expires_at timestamptz,
    fencing_token bigint NOT NULL DEFAULT 0,
    attempt_count integer NOT NULL DEFAULT 0,
    available_at timestamptz
);
CREATE INDEX runs_conversation ON {runs}.runs (conversation_id);
CREATE INDEX runs_open ON {runs}.runs (status) WHERE status NOT IN ('completed', 'cancelled', 'failed');

CREATE TABLE {runs}.tool_results (
    run_id text NOT NULL REFERENCES {runs}.runs (run_id),
    tool_call_id text NOT NULL,
    result jsonb NOT NULL,
    recorded_at timestamptz NOT NULL,
    PRIMARY KEY (run_id, tool_call_id)
);

CREATE TABLE {runs}.events (
    run_id text NOT NULL REFERENCES {runs}.runs (run_id),
    event_id integer NOT NULL,
    event text NOT NULL,
    data jsonb NOT NULL,
    dedupe_key text,
    created_at timestamptz NOT NULL,
    PRIMARY KEY (run_id, event_id),
    UNIQUE (run_id, dedupe_key)
);

CREATE TABLE {runs}.conversations (
    conversation_id text PRIMARY KEY,
    owner jsonb NOT NULL,
    created_at timestamptz NOT NULL
);

CREATE TABLE {runs}.turns (
    conversation_id text NOT NULL REFERENCES {runs}.conversations (conversation_id),
    position integer NOT NULL,
    run_id text NOT NULL UNIQUE REFERENCES {runs}.runs (run_id),
    turn jsonb NOT NULL,
    created_at timestamptz NOT NULL,
    PRIMARY KEY (conversation_id, position)
);
