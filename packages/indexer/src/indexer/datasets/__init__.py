"""Document table datasets (design `docs/implementation/rag-v2/table-datasets-design.md`).

Tables of every document format become datasets stored as Parquet and catalogued in PostgreSQL; questions over
them run model-written SQL that `sql_check` validates against an allowlist and `sandbox` runs in an isolated,
locked, in-memory DuckDB process.
"""
