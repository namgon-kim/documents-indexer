-- Reversible: no (forward only; later changes are new migrations).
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
