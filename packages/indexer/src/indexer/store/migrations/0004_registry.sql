-- Reversible: no (forward only; later changes are new migrations).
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
    updated_at timestamptz NOT NULL
);
