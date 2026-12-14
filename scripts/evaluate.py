"""Measure retrieval of annotated evidence: runs the `search` tool of the tool executor over the production stores.

    uv run --locked --env-file .env python -m scripts.evaluate cases.json --context context.json \\
        --objects-root DIR --base-instructions FILE [--channels all] [--rerank both] [--output result.json]

The database is the operator setting `INDEXER_DATABASE_URL` (migrated by the services; this does not migrate).
`--context` is the requester's `RequestContext` JSON as a front end would send it: the evaluation sees what that
requester would be given. The cases are described in `indexer.evaluation.cases`; the result is JSON (stdout, or
`--output`) with a summary on stderr. See docs/user-guide/03-integration.md.
"""
import argparse
import hashlib
import json
import logging
import os
import sys
from pathlib import Path

from indexer.contract.common import RequestContext
from indexer.contract.search import MAX_RANKED_LIMIT
from indexer.datasets.access import close_shared
from indexer.datasets.errors import DatasetQueryError
from indexer.evaluation.assembly import evaluation_agent
from indexer.evaluation.cases import CaseError, load_cases
from indexer.evaluation.content import ElementContent
from indexer.evaluation.runner import evaluate, variants
from indexer.evaluation.session import EvaluationError, EvaluationSession, ModelUseLog
from indexer.ingestion.assembly import assemble, postgres_stores, vector_index
from indexer.ingestion.runtime import IngestionSettings
from indexer.model_gateway.factory import build_gateway
from indexer.security import BaseInstructions
from indexer.security.gateway_assessor import GatewayAssessor
from indexer.store.db import DATABASE_URL_ENV, Database
from indexer.store.registry.postgres import PostgresModelRegistryStore


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cases", type=Path, help="JSON cases: id, query, group (optional), evidence [...]")
    parser.add_argument("--context", type=Path, required=True, help="the requester's RequestContext (JSON file)")
    parser.add_argument("--objects-root", type=Path, required=True, help="object store root directory")
    parser.add_argument("--base-instructions", type=Path, required=True,
                        help="security assessment base instructions file (as for run-worker)")
    parser.add_argument("--secrets-dir", type=Path, default=None)
    parser.add_argument("--qdrant-url", default=os.environ.get("INDEXER_QDRANT_URL", ""),
                        help="Qdrant server of the dense channel (default INDEXER_QDRANT_URL; none: lexical only)")
    parser.add_argument("--top-k", type=int, default=5, choices=range(1, MAX_RANKED_LIMIT + 1))
    parser.add_argument("--channels", choices=["lexical", "hybrid", "all"], default="all",
                        help="lexical only, lexical + dense, or both compared")
    parser.add_argument("--rerank", choices=["off", "on", "both"], default="off")
    parser.add_argument("--embedding-model", action="append", default=[], dest="embedding_models",
                        help="an embedding model id of the dense channel (repeat; default: the registry's default)")
    parser.add_argument("--output", type=Path, default=None, help="write the result JSON here (default: stdout)")
    return parser.parse_args(argv)


def _line(name: str, scores: dict) -> str:
    return (f"  {name:<16} hit {scores['hit_rate']:.3f}  recall {scores['recall']:.3f}  mrr {scores['mrr']:.3f}  "
            f"located {scores['located_hit_rate']:.3f}  p50 {scores['p50_ms']:.0f}ms  p95 {scores['p95_ms']:.0f}ms")


def summary(report: dict) -> str:
    snapshot = report["snapshot"]
    lines = [f"snapshot {snapshot['snapshot_id']}: {len(snapshot['documents'])} documents, "
             + f"{report['case_count']} cases, top-{report['top_k']}", "all cases, as each variant served them:"]
    for variant in report["variants"]:
        lines.append(_line(variant["name"], variant["overall"])
                     + f"  execution {variant['execution']}"
                     + (f"  unreadable {variant['unreadable_cases']}" if variant["unreadable_cases"] else ""))
    if report["unresolved_cases"]:
        lines.append(f"cases on documents this requester cannot read (never found): {report['unresolved_cases']}")
    compared = report["comparison"]
    lines.append(f"the same {compared['case_count']} cases for every variant "
                 f"({len(compared['excluded'])} left out: a step did not run as requested):")
    lines += [_line(name, scores) for name, scores in compared["variants"].items()]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    try:
        cases = load_cases(args.cases)
        context = RequestContext.model_validate_json(args.context.read_text(encoding="utf-8"))
    except (CaseError, OSError, ValueError) as error:
        print(f"evaluate: {error}", file=sys.stderr)
        return 2
    db = Database.from_url(os.environ.get(DATABASE_URL_ENV, ""))
    stores = None
    try:
        stores = postgres_stores(db, args.objects_root,
                                 vectors=vector_index(args.qdrant_url) if args.qdrant_url else None)
        gateway = build_gateway(PostgresModelRegistryStore(db), stores.documents, secrets_dir=args.secrets_dir)
        models = gateway.usage_sink = ModelUseLog()
        text = args.base_instructions.read_text(encoding="utf-8")
        base = BaseInstructions(version=hashlib.sha256(text.encode()).hexdigest()[:16], text=text)
        ingestion = assemble(stores, IngestionSettings(), base, assessor=GatewayAssessor(gateway), gateway=gateway)
        agent = evaluation_agent(stores, ingestion.search, ingestion.security, gateway)
        session = EvaluationSession(agent, context, embedding_model_ids=args.embedding_models)
        report = evaluate(session, cases, args.top_k, variants(args.channels, args.rerank),
                          ElementContent(agent.deps.models, agent.deps.datasets), models)
    except CaseError as error:  # a case that does not fit its document: nothing was searched
        print(f"evaluate: {error}", file=sys.stderr)
        return 2
    except (EvaluationError, DatasetQueryError) as error:
        print(f"evaluate: {error}", file=sys.stderr)
        return 1
    finally:
        close_shared(stores)
        db.close()
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    print(summary(report), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
