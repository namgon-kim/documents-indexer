-- Reversible: no (forward only; later changes are new migrations).
-- Stage 1-A security assessment and approval (contract 3.13, plan F-03 security.*, F-04 assessment lease).
-- Assessments, targets, decisions and settings revisions are append-only.
CREATE SCHEMA IF NOT EXISTS {security};

CREATE TABLE {security}.states (
    document_id text PRIMARY KEY REFERENCES {documents}.documents (document_id),
    classification text,
    assessment_coverage jsonb NOT NULL,
    assessment_state text NOT NULL,
    latest_assessment_id text,
    approval_state text NOT NULL,
    approval_basis_assessment_ids jsonb NOT NULL,
    state_version integer NOT NULL,
    updated_at timestamptz NOT NULL
);
CREATE INDEX states_pending ON {security}.states (document_id) WHERE approval_state = 'pending';

CREATE TABLE {security}.assessments (
    assessment_id text PRIMARY KEY,
    document_id text NOT NULL REFERENCES {documents}.documents (document_id),
    target_key text NOT NULL,
    execution_status text NOT NULL,
    classification text,
    record jsonb NOT NULL,
    assessed_at timestamptz NOT NULL,
    -- Recording order the 3.13 rules read (`assessed_at` alone does not order records of one instant).
    recorded_seq bigserial
);
CREATE INDEX assessments_document ON {security}.assessments (document_id, assessed_at);
CREATE INDEX assessments_document_order ON {security}.assessments (document_id, recorded_seq);

CREATE TABLE {security}.targets (
    assessment_id text NOT NULL REFERENCES {security}.assessments (assessment_id),
    item_index integer NOT NULL,
    document_id text NOT NULL,
    source_range_key text NOT NULL,
    evidence_kind text NOT NULL,
    content_hash text NOT NULL,
    PRIMARY KEY (assessment_id, item_index)
);
CREATE INDEX targets_lookup ON {security}.targets (document_id, source_range_key, evidence_kind, content_hash);

CREATE TABLE {security}.decisions (
    decision_id text PRIMARY KEY,
    document_id text NOT NULL REFERENCES {documents}.documents (document_id),
    decision text NOT NULL,
    record jsonb NOT NULL,
    decided_at timestamptz NOT NULL
);
CREATE INDEX decisions_document ON {security}.decisions (document_id, decided_at);

CREATE TABLE {security}.decision_assessments (
    decision_id text NOT NULL REFERENCES {security}.decisions (decision_id),
    assessment_id text NOT NULL REFERENCES {security}.assessments (assessment_id),
    PRIMARY KEY (decision_id, assessment_id)
);
CREATE INDEX decision_assessments_assessment ON {security}.decision_assessments (assessment_id);

-- One lease per document and assessment target: concurrent assessments of the same range share it.
CREATE TABLE {security}.assessment_leases (
    document_id text NOT NULL,
    target_key text NOT NULL,
    lease_owner text,
    lease_expires_at timestamptz,
    fencing_token bigint NOT NULL DEFAULT 0,
    attempt_count integer NOT NULL DEFAULT 0,
    available_at timestamptz,
    PRIMARY KEY (document_id, target_key)
);

CREATE TABLE {security}.settings_revisions (
    revision integer PRIMARY KEY,
    record jsonb NOT NULL,
    updated_at timestamptz NOT NULL
);
