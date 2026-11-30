"""Persistent stores (contract 4.5, plan F-02·F-03·F-04).

Each subpackage holds one store interface (`interface.py`), its in-memory implementation (`memory.py`) and its
PostgreSQL implementation (`postgres.py`). Stores never judge access: list operations take a predicate built by
`indexer.access` and only apply it. This package must not import `access`, `agent`, `tools` or `api`.
"""
