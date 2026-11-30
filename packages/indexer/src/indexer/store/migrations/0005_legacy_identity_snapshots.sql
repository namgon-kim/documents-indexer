-- Reversible: no (forward only; later changes are new migrations).
-- Numbered 0007 to stay clear of the 0005/0006 migrations being added in parallel (model registry settings).
-- Plan F-07 legacy job → generation numbers, F-08 legacy read snapshots, and the recording order of
-- security assessments that the 3.13 rules read (`assessed_at` alone does not order records of one instant).

CREATE TABLE {documents}.legacy_generations (
    document_id text NOT NULL REFERENCES {documents}.documents (document_id),
    job_id text NOT NULL,
    generation integer NOT NULL CHECK (generation >= 1),
    PRIMARY KEY (document_id, job_id),
    UNIQUE (document_id, generation)
);

ALTER TABLE {security}.assessments ADD COLUMN recorded_seq bigserial;
CREATE INDEX assessments_document_order ON {security}.assessments (document_id, recorded_seq);

CREATE SCHEMA IF NOT EXISTS {publication};

-- Snapshots referenced by runs and citations; removal follows the snapshot retention (contract 4.4 expires_at).
CREATE TABLE {publication}.legacy_snapshots (
    snapshot_id text PRIMARY KEY,
    index_name text NOT NULL,
    index_version text,
    record jsonb NOT NULL,
    captured_at timestamptz NOT NULL,
    expires_at timestamptz
);
CREATE INDEX legacy_snapshots_version ON {publication}.legacy_snapshots (index_name, index_version);
