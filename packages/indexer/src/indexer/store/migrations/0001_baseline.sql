-- Baseline schema of the store. Until the first release it is edited in place; a database created from an earlier
-- form of it is brought up to date by a one-off script (AGENTS.md). Release migrations follow as 0002_*.sql.

-- Stage 1-A document metadata (contract 2.4, plan F-03 documents.*).
CREATE SCHEMA IF NOT EXISTS {documents};

CREATE TABLE {documents}.documents (
    document_id text PRIMARY KEY,
    collection_id text NOT NULL,
    parent_document_id text REFERENCES {documents}.documents (document_id),
    attachment_path jsonb,
    owner_user_id text NOT NULL,
    owner_role text NOT NULL,
    title text,
    file_name text NOT NULL,
    media_type text NOT NULL,
    size_bytes bigint NOT NULL,
    source_sha256 text NOT NULL,
    source_object_key text NOT NULL,
    format text NOT NULL,
    category_segments jsonb,
    validity text NOT NULL,
    effective_date date,
    language text,
    data_policy jsonb NOT NULL,
    model_selection jsonb,
    conversation_id text,
    retention_expires_at timestamptz,
    legal_hold boolean NOT NULL,
    created_at timestamptz NOT NULL,
    deleted_at timestamptz,
    meta_version integer NOT NULL DEFAULT 1,
    -- How the uploader says a text source is to be read (contract 2.4 `source_reading`): only what was declared.
    source_reading jsonb,
    -- The OCR of the page reading the document declares (contract 2.4 `page_ocr`).
    page_ocr jsonb,
    CHECK ((parent_document_id IS NULL) = (attachment_path IS NULL))
);
-- No unique constraint on the source hash: inaccessible duplicates still get their own DocumentId (plan F-03).
CREATE INDEX documents_owner ON {documents}.documents (owner_user_id) WHERE deleted_at IS NULL;
CREATE INDEX documents_collection ON {documents}.documents (collection_id) WHERE deleted_at IS NULL;
CREATE INDEX documents_parent ON {documents}.documents (parent_document_id);
CREATE INDEX documents_source_sha256 ON {documents}.documents (source_sha256);

CREATE TABLE {documents}.tags (
    document_id text NOT NULL REFERENCES {documents}.documents (document_id),
    tag text NOT NULL,
    position integer NOT NULL,
    PRIMARY KEY (document_id, tag)
);
CREATE INDEX tags_tag ON {documents}.tags (tag);

CREATE TABLE {documents}.access_tags (
    document_id text NOT NULL REFERENCES {documents}.documents (document_id),
    tag text NOT NULL,
    position integer NOT NULL,
    PRIMARY KEY (document_id, tag)
);
CREATE INDEX access_tags_tag ON {documents}.access_tags (tag);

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

-- Stage 1-A model registration (contract 1.10, plan F-03 registry.*). Versions are immutable rows; only
-- credential references are stored, never credentials.
CREATE SCHEMA IF NOT EXISTS {registry};

CREATE TABLE {registry}.providers (
    provider_id text PRIMARY KEY,
    current_connection_version integer NOT NULL,
    display_name text NOT NULL,
    enabled boolean NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE TABLE {registry}.provider_versions (
    provider_id text NOT NULL REFERENCES {registry}.providers (provider_id),
    connection_version integer NOT NULL,
    provider_kind text NOT NULL,
    base_url text NOT NULL,
    credential_ref text,
    data_location text NOT NULL,
    created_at timestamptz NOT NULL,
    PRIMARY KEY (provider_id, connection_version)
);

CREATE TABLE {registry}.models (
    model_id text PRIMARY KEY,
    current_version integer NOT NULL,
    enabled boolean NOT NULL,
    availability jsonb NOT NULL
);

CREATE TABLE {registry}.model_versions (
    model_id text NOT NULL REFERENCES {registry}.models (model_id),
    model_version integer NOT NULL,
    provider_id text NOT NULL REFERENCES {registry}.providers (provider_id),
    model_type text NOT NULL,
    provider_model_name text NOT NULL,
    display_name text NOT NULL,
    settings jsonb NOT NULL,
    capabilities jsonb NOT NULL,
    settings_hash text NOT NULL,
    created_at timestamptz NOT NULL,
    PRIMARY KEY (model_id, model_version)
);
CREATE INDEX model_versions_provider ON {registry}.model_versions (provider_id);

CREATE TABLE {registry}.task_defaults (
    task_type text PRIMARY KEY,
    model_id text NOT NULL REFERENCES {registry}.models (model_id),
    fallback_model_ids jsonb NOT NULL,
    updated_by jsonb NOT NULL,
    updated_at timestamptz NOT NULL,
    page_ocr jsonb  -- `layout_analysis` only (contract 2.4 `page_ocr`): the operator default of the page reading
);

-- Document model of each generation (contract 2, 3.2, 3.4, 4.1, 4.3, 4.5 ModelStore;
-- plan P-03, P-05). Store module `store.model` owns this schema.

CREATE SCHEMA IF NOT EXISTS {model};

-- Per-document generation counter (4.1 latest_generation; plan P-05 issuance under the document row lock).
CREATE TABLE {model}.document_generations (
    document_id text PRIMARY KEY REFERENCES {documents}.documents (document_id),
    latest_generation integer NOT NULL CHECK (latest_generation >= 1)
);

-- One row per issued generation. `status` is the store-side write gate until publication manifests exist:
-- `preparing` accepts writes under the generation lease, `sealed` is immutable.
CREATE TABLE {model}.generations (
    document_id text NOT NULL REFERENCES {model}.document_generations (document_id),
    generation integer NOT NULL CHECK (generation >= 1),
    status text NOT NULL CHECK (status IN ('preparing', 'sealed')),
    model_version jsonb,
    overview jsonb,
    created_at timestamptz NOT NULL,
    sealed_at timestamptz,
    lease_owner text,
    lease_expires_at timestamptz,
    fencing_token bigint NOT NULL DEFAULT 0,
    attempt_count integer NOT NULL DEFAULT 0,
    available_at timestamptz,
    PRIMARY KEY (document_id, generation)
);

CREATE TABLE {model}.source_units (
    document_id text NOT NULL,
    generation integer NOT NULL,
    source_unit_id text NOT NULL,
    unit_kind text NOT NULL,
    ordinal integer NOT NULL,
    record jsonb NOT NULL,  -- SourceUnit without evidence_coverage (kept in {model}.coverage)
    PRIMARY KEY (document_id, generation, source_unit_id),
    FOREIGN KEY (document_id, generation) REFERENCES {model}.generations (document_id, generation)
);

-- Common skeleton as columns, the extension as type/version/data (plan P-03 구현 결정).
CREATE TABLE {model}.elements (
    document_id text NOT NULL,
    generation integer NOT NULL,
    element_id text NOT NULL,
    element_type text NOT NULL,
    text_role text,
    parent_element_id text,
    ord integer NOT NULL,
    text text NOT NULL,
    quality_status text NOT NULL,
    source_unit_ids text[] NOT NULL,
    skeleton jsonb NOT NULL,  -- style, source_locations, region_ids, provenance
    extension_type text,
    extension_version text,
    extension_data jsonb,
    PRIMARY KEY (document_id, generation, element_id),
    FOREIGN KEY (document_id, generation) REFERENCES {model}.generations (document_id, generation),
    CHECK ((extension_type IS NULL) = (extension_data IS NULL))
);
CREATE INDEX elements_listing ON {model}.elements
    (document_id, generation, (coalesce(parent_element_id, '')), ord, element_id);
CREATE INDEX elements_type ON {model}.elements (document_id, generation, element_type);
CREATE INDEX elements_source_units ON {model}.elements USING gin (source_unit_ids);

CREATE TABLE {model}.relations (
    document_id text NOT NULL,
    generation integer NOT NULL,
    relation_id text NOT NULL,
    relation_type text NOT NULL,
    record jsonb NOT NULL,
    PRIMARY KEY (document_id, generation, relation_id),
    FOREIGN KEY (document_id, generation) REFERENCES {model}.generations (document_id, generation)
);

-- EvidenceCoverage per source unit (and region when given) and evidence kind (3.4).
CREATE TABLE {model}.coverage (
    document_id text NOT NULL,
    generation integer NOT NULL,
    source_unit_id text NOT NULL,
    region_id text NOT NULL DEFAULT '',  -- '' = the whole source unit
    evidence_kind text NOT NULL,
    record jsonb NOT NULL,
    PRIMARY KEY (document_id, generation, source_unit_id, region_id, evidence_kind),
    FOREIGN KEY (document_id, generation, source_unit_id)
        REFERENCES {model}.source_units (document_id, generation, source_unit_id)
);

-- 4.3 lineage into a generation from an earlier one.
CREATE TABLE {model}.lineage (
    document_id text NOT NULL,
    from_generation integer NOT NULL,
    to_generation integer NOT NULL,
    mappings jsonb NOT NULL,
    PRIMARY KEY (document_id, to_generation, from_generation),
    FOREIGN KEY (document_id, to_generation) REFERENCES {model}.generations (document_id, generation),
    CHECK (from_generation < to_generation)
);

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

-- Document processing state, source units and change events (contract 3.1, 3.2, 3.14; plan F-03
-- documents.processing / documents.change_events) and basic publication (contract 4.1, 4.2).
CREATE TABLE {documents}.processing (
    document_id text PRIMARY KEY REFERENCES {documents}.documents (document_id),
    phase text NOT NULL,
    paused boolean NOT NULL,
    record jsonb NOT NULL,  -- DocumentProcessingState
    state_version integer NOT NULL
);

-- Pre-inspection source units of the document (3.2), before any generation; evidence coverage is kept per
-- generation in {model}.coverage.
CREATE TABLE {documents}.source_units (
    document_id text NOT NULL REFERENCES {documents}.documents (document_id),
    source_unit_id text NOT NULL,
    unit_kind text NOT NULL,
    ordinal integer NOT NULL,
    record jsonb NOT NULL,
    PRIMARY KEY (document_id, source_unit_id)
);

CREATE TABLE {documents}.change_events (
    document_id text NOT NULL REFERENCES {documents}.documents (document_id),
    event_id text NOT NULL,
    record jsonb NOT NULL,
    requested_at timestamptz NOT NULL,
    recorded_seq bigserial,
    PRIMARY KEY (document_id, event_id)
);

CREATE SCHEMA IF NOT EXISTS {publication};

-- 4.2 publication manifests: one per (document, generation).
CREATE TABLE {publication}.manifests (
    publication_id text PRIMARY KEY,
    document_id text NOT NULL REFERENCES {documents}.documents (document_id),
    generation integer NOT NULL,
    status text NOT NULL CHECK (status IN ('preparing', 'ready', 'committing', 'active', 'superseded',
                                           'retired', 'aborted')),
    record jsonb NOT NULL,
    created_at timestamptz NOT NULL,
    UNIQUE (document_id, generation),
    FOREIGN KEY (document_id, generation) REFERENCES {model}.generations (document_id, generation)
);
-- At most one active publication per document (4.2).
CREATE UNIQUE INDEX manifests_active ON {publication}.manifests (document_id) WHERE status = 'active';

-- 4.1 active pointer; `latest_generation` stays with the issuing counter ({model}.document_generations).
CREATE TABLE {publication}.document_state (
    document_id text PRIMARY KEY REFERENCES {documents}.documents (document_id),
    active_generation integer NOT NULL,
    active_publication_id text NOT NULL REFERENCES {publication}.manifests (publication_id)
);

-- Search representations, publication memberships, embedding records and read snapshots (contract 4.2, 4.4,
-- 5.1; plan P-06, P-07, P-09, P-12) and the PostgreSQL lexical index (plan P-10 decision).

-- 5.1 representations: immutable and shared by generations (the id hashes the immutable fields).
CREATE TABLE {model}.representations (
    representation_id text PRIMARY KEY,
    document_id text NOT NULL REFERENCES {documents}.documents (document_id),
    kind text NOT NULL,
    element_type text NOT NULL,
    page_numbers integer[],
    excluded_from_fact_search boolean NOT NULL,
    record jsonb NOT NULL
);
CREATE INDEX representations_document ON {model}.representations (document_id);

-- 5.1 one embedding record per representation and embedding space.
CREATE TABLE {model}.embedding_records (
    representation_id text NOT NULL REFERENCES {model}.representations (representation_id) ON DELETE CASCADE,
    embedding_contract text NOT NULL,
    embedding_input_hash text NOT NULL,
    split_bytes integer CHECK (split_bytes > 0),  -- the split plan's input limit (NULL: whole), fixed at the record
    record jsonb NOT NULL,
    PRIMARY KEY (representation_id, embedding_contract)
);
CREATE INDEX embedding_records_input ON {model}.embedding_records (embedding_contract, embedding_input_hash);
-- Input limits a space's provider showed by length errors (learned, only lowered), with the time learned: a new
-- split plan uses the lowest; a snapshot uses those learned before it was captured.
CREATE TABLE {model}.space_input_limits (
    embedding_contract text NOT NULL,
    max_input_bytes integer NOT NULL CHECK (max_input_bytes > 0),
    learned_at timestamptz NOT NULL,
    PRIMARY KEY (embedding_contract, max_input_bytes)
);
-- A limit one run (its snapshot) lowered for its own queries after a length error.
CREATE TABLE {model}.snapshot_input_limits (
    snapshot_id text NOT NULL,
    embedding_contract text NOT NULL,
    max_input_bytes integer NOT NULL CHECK (max_input_bytes > 0),
    PRIMARY KEY (snapshot_id, embedding_contract)
);

-- 5.1 memberships: the representations of one publication with the generation's attributes.
CREATE TABLE {publication}.memberships (
    publication_id text NOT NULL REFERENCES {publication}.manifests (publication_id),
    representation_id text NOT NULL REFERENCES {model}.representations (representation_id),
    document_id text NOT NULL,
    quality_status text NOT NULL,
    validity text NOT NULL,
    record jsonb NOT NULL,
    PRIMARY KEY (publication_id, representation_id)
);
CREATE INDEX memberships_representation ON {publication}.memberships (representation_id);

-- 4.4 read snapshots: the fixed upper bound of accessible documents with their visible publication (internal
-- filter value, candidate A) and the snapshot-time scope values (`DocumentVisibility`).
CREATE TABLE {publication}.snapshots (
    snapshot_id text PRIMARY KEY,
    captured_at timestamptz NOT NULL,
    expires_at timestamptz,
    record jsonb NOT NULL
);
CREATE TABLE {publication}.snapshot_documents (
    snapshot_id text NOT NULL REFERENCES {publication}.snapshots (snapshot_id) ON DELETE CASCADE,
    document_id text NOT NULL,
    publication_id text REFERENCES {publication}.manifests (publication_id),
    record jsonb NOT NULL,
    PRIMARY KEY (snapshot_id, document_id)
);
CREATE INDEX snapshot_documents_publication ON {publication}.snapshot_documents (publication_id);

CREATE SCHEMA IF NOT EXISTS {search};

-- Lexical channel (plan P-10: PostgreSQL). `folded` is the NFKC case-folded text for substring channels and
-- `skeleton` its letters and digits only, for the exact-match candidate scan; `identifiers` are canonical
-- identifiers of the text (`search.lexical_rules.identifiers`).
CREATE TABLE {search}.lexical (
    representation_id text PRIMARY KEY REFERENCES {model}.representations (representation_id) ON DELETE CASCADE,
    document_id text NOT NULL,
    text text NOT NULL,
    folded text NOT NULL,
    skeleton text NOT NULL,
    tsv tsvector NOT NULL,
    identifiers text[] NOT NULL
);
CREATE INDEX lexical_tsv ON {search}.lexical USING gin (tsv);
CREATE INDEX lexical_identifiers ON {search}.lexical USING gin (identifiers);
CREATE INDEX lexical_document ON {search}.lexical (document_id);

-- Document progress events (contract 10.3 document.*; plan X-11): appended in the transaction of the change they
-- report; `event_id` increases monotonically inside the document and is the SSE `id` (Last-Event-ID).
CREATE TABLE {documents}.events (
    document_id text NOT NULL REFERENCES {documents}.documents (document_id),
    event_id integer NOT NULL,
    event text NOT NULL,
    data jsonb NOT NULL,
    recorded_at timestamptz NOT NULL,
    PRIMARY KEY (document_id, event_id)
);

-- Table datasets (design table-datasets §6.3): the rows live in Parquet objects; this schema catalogs them per
-- generation. `content_hash` is the logical content and makes a repeated write of the same dataset a no-op.
CREATE SCHEMA IF NOT EXISTS {dataset};

CREATE TABLE {dataset}.datasets (
    dataset_id text PRIMARY KEY,
    document_id text NOT NULL,
    generation integer NOT NULL,
    element_id text NOT NULL,
    status text NOT NULL CHECK (status IN ('preparing', 'ready', 'failed')),
    content_hash text,
    record jsonb NOT NULL,
    created_at timestamptz NOT NULL,
    ready_at timestamptz,
    UNIQUE (document_id, generation, element_id),
    FOREIGN KEY (document_id, generation) REFERENCES {model}.generations (document_id, generation)
);

CREATE TABLE {dataset}.files (
    dataset_id text NOT NULL REFERENCES {dataset}.datasets (dataset_id) ON DELETE CASCADE,
    layer text NOT NULL CHECK (layer IN ('cells', 'records')),
    object_key text NOT NULL,
    sha256 text NOT NULL,
    bytes bigint NOT NULL,
    rows bigint NOT NULL,
    PRIMARY KEY (dataset_id, layer)
);

CREATE TABLE {dataset}.columns (
    dataset_id text NOT NULL REFERENCES {dataset}.datasets (dataset_id) ON DELETE CASCADE,
    ordinal integer NOT NULL,
    physical_name text NOT NULL,
    name text NOT NULL,
    sql_type text NOT NULL,
    value_type text NOT NULL,
    role text NOT NULL,
    unit text,
    record jsonb NOT NULL,
    PRIMARY KEY (dataset_id, ordinal)
);

CREATE TABLE {dataset}.generations (
    document_id text NOT NULL,
    generation integer NOT NULL,
    table_count integer NOT NULL,
    ready_count integer NOT NULL,
    failed_count integer NOT NULL,
    verified_at timestamptz NOT NULL,
    PRIMARY KEY (document_id, generation),
    FOREIGN KEY (document_id, generation) REFERENCES {model}.generations (document_id, generation)
);
