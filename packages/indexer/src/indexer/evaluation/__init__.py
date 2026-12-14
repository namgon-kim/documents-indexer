"""Retrieval-stage quality evaluation (issue #54): annotated cases are run through the `search` tool of the tool
executor — the path a question's search takes — and scored by where the right evidence is among the provided hits.

- `cases`: the case file (`cases.json`) and its evidence locations;
- `documents`: the cases resolved against the metadata stored at upload (the source units each document has), so a
  place a document does not have stops the evaluation and a place means the source unit a hit is located by;
- `location`: whether a provided hit is the evidence a case names (a page, a sheet range, a slide, an HWP section,
  a table cell, a line of the provided excerpt);
- `metrics`: hit rate, recall, MRR, latency percentiles and per-group aggregates;
- `session`: the evaluation's read snapshot and its calls through the executor;
- `runner`: the variants (channels, reranking) over one session and the result report.

There is no search endpoint here (contract 10.2): `scripts/evaluate.py` assembles the same stores and services as
`run-worker`.
"""
