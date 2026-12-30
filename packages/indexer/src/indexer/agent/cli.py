"""`run-worker`: the question runtime as a process (plan 2.3 진입점; contract 8.6).

    run-worker --objects-root DIR [--once]

Leases open runs from `RunStore` (`claim_next`: new runs and runs whose runtime stopped) and executes them; a run
held by a live lease elsewhere is not touched. The database is the operator setting `INDEXER_DATABASE_URL`;
models come from the model registry in that database (credentials by reference).
"""
import argparse
import os
import signal
import threading
import uuid
from pathlib import Path

from indexer.agent.assembly import assemble_agent
from indexer.datasets.access import close_shared
from indexer.ingestion.assembly import postgres_stores, query_services, vector_index
from indexer.model_gateway.factory import build_gateway
from indexer.observability import configure_logging
from indexer.store.db import DATABASE_URL_ENV, Database, migrate
from indexer.store.registry.postgres import PostgresModelRegistryStore


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="run-worker", description="Execute question runs (Agent runtime).")
    parser.add_argument("--objects-root", type=Path, required=True, help="object store root directory")
    parser.add_argument("--secrets-dir", type=Path, default=None)
    parser.add_argument("--qdrant-url", default=os.environ.get("INDEXER_QDRANT_URL", ""),
                        help="Qdrant server of the dense channels (default INDEXER_QDRANT_URL; none: lexical only)")
    parser.add_argument("--idle-seconds", type=float, default=1.0)
    parser.add_argument("--once", action="store_true", help="run until no open run is left, then exit")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    configure_logging()
    db = Database.from_url(os.environ.get(DATABASE_URL_ENV, ""))
    stores = None
    try:
        migrate(db)
        stores = postgres_stores(db, args.objects_root,
                                 vectors=vector_index(args.qdrant_url) if args.qdrant_url else None)
        gateway = build_gateway(PostgresModelRegistryStore(db), stores.documents, secrets_dir=args.secrets_dir)
        search, security = query_services(stores, gateway)
        agent = assemble_agent(stores, search, security, gateway)
        owner = f"run-worker-{uuid.uuid4()}"
        if args.once:
            while agent.work_once(owner):
                pass
            return 0
        stop = threading.Event()
        for signum in (signal.SIGINT, signal.SIGTERM):
            signal.signal(signum, lambda *_: stop.set())
        while not stop.is_set():
            if not agent.work_once(owner):
                stop.wait(args.idle_seconds)
        return 0
    finally:
        close_shared(stores)  # the query processes of table datasets
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
