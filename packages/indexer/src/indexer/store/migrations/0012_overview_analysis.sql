-- Reversible: no (forward only; later changes are new migrations).
-- What the overview call of a document told of the whole document (#58, contract 2.10): its language and type,
-- kept as the structured answer under the reuse key of the overview it came with (`representation_version`, the digest
-- of the exact model input), so a reused overview carries its analysis and a publication reads it as it was told.
-- Only analyses of an overview that covers the whole document are kept. Store module `store.model` owns this table.

CREATE TABLE {model}.overview_analyses (
    document_id text NOT NULL REFERENCES {documents}.documents (document_id),
    representation_version text NOT NULL,
    language text,
    semantic_type text,
    PRIMARY KEY (document_id, representation_version)
);
