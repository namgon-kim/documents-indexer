-- Reversible: no (forward only; later changes are new migrations).
-- The OCR of the page reading (contract 2.4 `page_ocr`): what a document declares, and the operator default that
-- belongs to the `layout_analysis` task default.
ALTER TABLE {documents}.documents ADD COLUMN page_ocr jsonb;
ALTER TABLE {registry}.task_defaults ADD COLUMN page_ocr jsonb;
