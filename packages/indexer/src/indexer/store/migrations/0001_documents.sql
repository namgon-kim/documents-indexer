-- Reversible: no (forward only; later changes are new migrations).
-- Stage 1-A document metadata (contract 2.4, plan F-03 documents.*).
CREATE SCHEMA IF NOT EXISTS {documents};

CREATE TABLE {documents}.documents (
    document_id text PRIMARY KEY,
    collection_id text NOT NULL,
    parent_document_id text REFERENCES {documents}.documents (document_id),
    attachment_path jsonb,
    owner_user_id text,
    owner_role text,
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
    CHECK ((owner_user_id IS NULL) = (owner_role IS NULL)),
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
