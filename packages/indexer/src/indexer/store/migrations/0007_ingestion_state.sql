-- Reversible: no (forward only; later changes are new migrations).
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
