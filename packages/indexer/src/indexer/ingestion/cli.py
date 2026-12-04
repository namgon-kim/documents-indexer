"""`ingest-worker`: the ingestion job loop as a process (plan 2.3 진입점; group 1 I-05 step 3).

    ingest-worker --objects-root DIR --base-instructions FILE --quality-failure hold_for_review \
        [--queues inspect,assess_security,extract,publish,delete_document] [--once]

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
        settings = IngestionSettings(quality=QualityPolicy(args.max_missing_unit_ratio, args.max_failed_region_ratio,
                                                           args.quality_failure))
        ingestion = assemble(stores, settings, base, assessor=GatewayAssessor(gateway), gateway=gateway)
        worker = ingestion.worker(kinds=[JobKind(name.strip()) for name in args.queues.split(",") if name.strip()])
        if args.once:
            worker.run_until_idle()
            return 0
        stop = threading.Event()
        for signum in (signal.SIGINT, signal.SIGTERM):
            signal.signal(signum, lambda *_: stop.set())
        worker.run_forever(stop, args.idle_seconds)
        return 0
    finally:
        close_shared(stores)  # the query processes of table datasets
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
