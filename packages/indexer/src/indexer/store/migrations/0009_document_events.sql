-- Reversible: no (forward only; later changes are new migrations).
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
