-- Reversible: no (forward only; later changes are new migrations).
-- Ingestion job queue (contract 3.12 Job, plan F-03 jobs.jobs, F-04 lease, group 1 I-05).
-- Lease columns follow `store.lease`; `payload`/`result` hold the step's internal inputs and outputs.
CREATE SCHEMA IF NOT EXISTS {jobs};

CREATE TABLE {jobs}.jobs (
    job_id text PRIMARY KEY,
    job_kind text NOT NULL,
    document_id text NOT NULL REFERENCES {documents}.documents (document_id),
    parent_job_id text REFERENCES {jobs}.jobs (job_id),
    region_ids jsonb,
    priority integer NOT NULL,
    status text NOT NULL CHECK (status IN ('queued', 'leased', 'succeeded', 'retry_wait', 'failed', 'paused',
                                           'cancelled')),
    idempotency_key text NOT NULL UNIQUE,
    expected_generation integer,
    payload jsonb NOT NULL,
    result jsonb,
    progress jsonb,  -- outputs a running job confirmed under its fence (`save_progress`), reused by later attempts
    error jsonb,
    lease_owner text,
    lease_expires_at timestamptz,
    fencing_token bigint NOT NULL DEFAULT 0,
    attempt_count integer NOT NULL DEFAULT 0,
    available_at timestamptz,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    CHECK ((status = 'leased') = (lease_owner IS NOT NULL))
);
-- Claim scan: queued work by priority, then age; per-document lookups for propagation and fairness.
CREATE INDEX jobs_claim ON {jobs}.jobs (priority DESC, created_at, job_id) WHERE status = 'queued';
CREATE INDEX jobs_retry ON {jobs}.jobs (available_at) WHERE status = 'retry_wait';
CREATE INDEX jobs_leased ON {jobs}.jobs (lease_expires_at) WHERE status = 'leased';
CREATE INDEX jobs_document ON {jobs}.jobs (document_id, created_at);
CREATE INDEX jobs_parent ON {jobs}.jobs (parent_job_id);
