-- Reversible: no (forward only; later changes are new migrations).
-- Document model of each generation (contract 2, 3.2, 3.4, 4.1, 4.3, 4.5 ModelStore/DatasetStore;
-- plan P-03, P-05, P-17). Store module `store.model` owns this schema.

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

-- 2.5.8 datasets (plan P-17 물리 설계): rows keyed by row index, values as JSONB map<ordinal, TypedValue>.
CREATE TABLE {model}.datasets (
    dataset_id text PRIMARY KEY,
    document_id text NOT NULL,
    generation integer NOT NULL,
    status text NOT NULL CHECK (status IN ('preparing', 'ready')),
    record jsonb NOT NULL,
    row_count integer NOT NULL,
    FOREIGN KEY (document_id, generation) REFERENCES {model}.generations (document_id, generation)
);
CREATE INDEX datasets_generation ON {model}.datasets (document_id, generation);

CREATE TABLE {model}.dataset_batches (
    dataset_id text NOT NULL REFERENCES {model}.datasets (dataset_id),
    batch_key text NOT NULL,
    content_hash text NOT NULL,
    row_count integer NOT NULL,
    PRIMARY KEY (dataset_id, batch_key)
);

CREATE TABLE {model}.dataset_rows (
    dataset_id text NOT NULL REFERENCES {model}.datasets (dataset_id),
    row_index integer NOT NULL CHECK (row_index >= 0),
    batch_key text NOT NULL,
    source_row integer NOT NULL,
    row_kind text NOT NULL,
    hidden boolean NOT NULL,
    "values" jsonb NOT NULL,
    PRIMARY KEY (dataset_id, row_index),
    FOREIGN KEY (dataset_id, batch_key) REFERENCES {model}.dataset_batches (dataset_id, batch_key)
);
