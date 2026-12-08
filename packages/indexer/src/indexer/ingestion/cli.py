"""`ingest-worker`: the ingestion job loop as a process (plan 2.3 진입점; group 1 I-05 step 3).

    ingest-worker --objects-root DIR --base-instructions FILE --quality-failure hold_for_review \
        [--queues inspect,assess_security,extract,publish,delete_document] [--workers N] [--once]

`--workers` job loops run in the process, each claiming jobs on its own, so an extraction waiting for a parser does
not hold back the jobs of other documents (deletions, publications). The layout route's limits (`--parser-timeout-
seconds`, `--layout-call-deadline-seconds`, `--layout-range-pages`) default to `IngestionSettings`.

The database is the operator setting `INDEXER_DATABASE_URL` (plan F-02); migrations are applied first.
Models come from the model registry in that database; credentials by reference (environment, `--secrets-dir`).
The quality gate has no product default (group 1 I-09), so its action and thresholds are required options.
"""
import argparse
import hashlib
import logging
import os
import signal
import threading
from pathlib import Path

from indexer.contract.jobs import JobKind
from indexer.datasets.access import close_shared
from indexer.ingestion.assembly import assemble, postgres_stores, vector_index
from indexer.ingestion.quality import QualityPolicy
from indexer.ingestion.runtime import IngestionSettings
from indexer.model_gateway.factory import build_gateway
from indexer.security import BaseInstructions
from indexer.security.gateway_assessor import GatewayAssessor
from indexer.store.db import DATABASE_URL_ENV, Database, migrate
from indexer.store.registry.postgres import PostgresModelRegistryStore


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="ingest-worker", description="Run ingestion jobs from the queue.")
    parser.add_argument("--objects-root", type=Path, required=True, help="object store root directory")
    parser.add_argument("--base-instructions", type=Path, required=True,
                        help="security assessment base instructions file (versioned by its content hash)")
    parser.add_argument("--quality-failure", choices=["publish_with_warnings", "hold_for_review"], required=True)
    parser.add_argument("--max-missing-unit-ratio", type=float, required=True)
    parser.add_argument("--max-failed-region-ratio", type=float, required=True)
    parser.add_argument("--queues", default=",".join(kind.value for kind in (
        JobKind.INSPECT, JobKind.ASSESS_SECURITY, JobKind.EXTRACT, JobKind.PUBLISH, JobKind.DELETE_DOCUMENT)))
    parser.add_argument("--secrets-dir", type=Path, default=None)
    parser.add_argument("--qdrant-url", default=os.environ.get("INDEXER_QDRANT_URL", ""),
                        help="Qdrant server of the dense channels (default INDEXER_QDRANT_URL; none: lexical only)")
    parser.add_argument("--workers", type=int, default=2, help="job loops in this process (default 2)")
    parser.add_argument("--parser-timeout-seconds", type=float, default=None,
                        help="read timeout of one parser call (default: the parser's own setting)")
    parser.add_argument("--layout-call-deadline-seconds", type=float, default=None,
                        help="how long a job waits for one parser call before it records the call as timed out")
    parser.add_argument("--layout-range-pages", type=int, default=None,
                        help="consecutive pages read by one parser call (1-100: the synchronous page limit)")
    parser.add_argument("--idle-seconds", type=float, default=1.0)
    parser.add_argument("--once", action="store_true", help="run until the queue is idle, then exit")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per HTTP request drowned the job logs
    db = Database.from_url(os.environ.get(DATABASE_URL_ENV, ""))
    stores = None
    try:
        migrate(db)
        stores = postgres_stores(db, args.objects_root,
                                 vectors=vector_index(args.qdrant_url) if args.qdrant_url else None)
        gateway = build_gateway(PostgresModelRegistryStore(db), stores.documents, secrets_dir=args.secrets_dir)
        text = args.base_instructions.read_text(encoding="utf-8")
        base = BaseInstructions(version=hashlib.sha256(text.encode()).hexdigest()[:16], text=text)
        layout = {name: value for name, value in (
            ("parser_timeout_seconds", args.parser_timeout_seconds),
            ("layout_call_deadline_seconds", args.layout_call_deadline_seconds),
            ("layout_range_pages", args.layout_range_pages)) if value is not None}
        settings = IngestionSettings(quality=QualityPolicy(args.max_missing_unit_ratio, args.max_failed_region_ratio,
                                                           args.quality_failure), **layout)
        ingestion = assemble(stores, settings, base, assessor=GatewayAssessor(gateway), gateway=gateway)
        kinds = [JobKind(name.strip()) for name in args.queues.split(",") if name.strip()]
        workers = [ingestion.worker(kinds=kinds) for _ in range(max(1, args.workers))]
        if args.once:
            workers[0].run_until_idle()
            return 0
        stop = threading.Event()
        for signum in (signal.SIGINT, signal.SIGTERM):
            signal.signal(signum, lambda *_: stop.set())
        threads = [threading.Thread(target=worker.run_forever, args=(stop, args.idle_seconds), name=worker.owner)
                   for worker in workers]
        for thread in threads:
            thread.start()
        while any(thread.is_alive() for thread in threads):  # signals reach the main thread between the joins
            for thread in threads:
                thread.join(timeout=1.0)
        return 0
    finally:
        close_shared(stores)  # the query processes of table datasets
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
