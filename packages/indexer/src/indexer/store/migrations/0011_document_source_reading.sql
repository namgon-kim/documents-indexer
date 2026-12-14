-- Reversible: no (forward only; later changes are new migrations).
-- How the uploader says a text source is to be read (contract 2.4 `source_reading`): only what was declared.
ALTER TABLE {documents}.documents ADD COLUMN source_reading jsonb;
