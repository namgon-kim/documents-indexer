-- Reversible: no (forward only; later changes are new migrations).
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

-- The earlier JSONB rows of XLSX datasets are replaced by the Parquet datasets above (no data is carried over).
DROP TABLE IF EXISTS {model}.dataset_rows;
DROP TABLE IF EXISTS {model}.dataset_batches;
DROP TABLE IF EXISTS {model}.datasets;
