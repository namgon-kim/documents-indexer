"""`extract` job: first-pass extraction, model construction and the quality gate (contract 3.1 `extracting`;
group 1 I-09 minimal gate, plan P-02 model build).

- Native and plain-text formats reuse the content the assessment read (`assess.load_local_content`); page formats
  go through the layout route (`routes.layout`, model gateway). The raw parser result is stored under the job's
  key before the model is built, so a retried job does not call the parser again.
- Every attempt builds into a newly issued generation under that generation's lease (`ModelStore`), seals it
  and only then completes the job; an abandoned attempt leaves a `preparing` generation nobody publishes.
- Quality gate: a failed gate either holds the document for review (`held_for_review`, no publication) or
  publishes with `quality_warnings`, as the operator's policy says.
"""
import json
from io import BytesIO
from typing import Any

from indexer.contract.common import AttemptId
from indexer.contract.errors import ErrorCategory, make_error
from indexer.contract.ingestion import FailureReason, ProcessingPhase, UserAction
from indexer.contract.source_units import SourceUnitKind
from indexer.ingestion.failures import DocumentFailed, RetryLater
from indexer.ingestion.formats import NATIVE_FORMATS, PLAIN_TEXT_FORMATS
from indexer.ingestion.model_build import BuildOptions, build_model
from indexer.ingestion.parser_output import ParserOutput
from indexer.ingestion.quality import evaluate
from indexer.ingestion.routes.layout import parse_layout
from indexer.ingestion.runtime import document_prefix
from indexer.ingestion.scheduler.pipeline import publish_after
from indexer.ingestion.workers.assess import load_local_content
from indexer.ingestion.workers.context import JobContext
from indexer.ingestion.workers.inspect import specs_of
from indexer.store.base import new_uuid7
from indexer.store.documents.interface import DocumentRecord
from indexer.store.errors import StoreError

# Gateway errors that end the document's first pass: no usable parser model under its policy and settings.
_PERMANENT_MODEL_ERRORS = {"MODEL_UNAVAILABLE", "MODEL_NOT_FOUND", "MODEL_TYPE_MISMATCH",
                           "EXTERNAL_PROCESSING_DISABLED", "INVALID_REQUEST"}


def _raw_key(ctx: JobContext) -> str:
    return f"{document_prefix(ctx.document_id)}/raw/{ctx.record.job_id}/layout.json"


def _layout_output(ctx: JobContext, record: DocumentRecord, page_count: int) -> dict[str, Any]:
    objects, key = ctx.runtime.stores.objects, _raw_key(ctx)
    try:
        with objects.get(key) as stream:
            return json.loads(stream.read())
    except StoreError as error:
        if error.code != "RESOURCE_NOT_FOUND":
            raise
    if ctx.runtime.gateway is None:
        raise RetryLater(make_error("DEPENDENCY_UNAVAILABLE", "문서 파서가 연결되지 않았습니다."))
    with ctx.source_file(record) as path:
        try:
            raw = parse_layout(ctx.runtime.gateway, record.document, path, page_count,
                               timeout_seconds=ctx.runtime.settings.parser_timeout_seconds)
        except Exception as error:  # gateway errors carry the contract `Error` (model_gateway, 1.8)
            contract_error = getattr(error, "error", None)
            if contract_error is None or not hasattr(contract_error, "code"):
                raise
            if contract_error.code in _PERMANENT_MODEL_ERRORS:
                raise DocumentFailed(FailureReason.PROVIDER_UNAVAILABLE, contract_error,
                                     UserAction.CONTACT_OPERATOR) from error
            raise RetryLater(contract_error) from error
    objects.put(key, BytesIO(json.dumps(raw, ensure_ascii=False, sort_keys=True).encode()))
    return raw


def parser_output(ctx: JobContext, record: DocumentRecord) -> ParserOutput:
    document = record.document
    units = ctx.runtime.stores.documents.list_source_units(ctx.document_id)
    specs = specs_of(units)
    if document.format in NATIVE_FORMATS | PLAIN_TEXT_FORMATS:
        content = load_local_content(ctx, record)
        return ParserOutput(ctx.document_id, document.format, content.provider, content.elements, units=specs)
    pages = sum(unit.unit_kind == SourceUnitKind.PAGE for unit in units)
    raw = _layout_output(ctx, record, pages)
    return ParserOutput(ctx.document_id, document.format, raw["provider"], raw["elements"], page_count=pages,
                        failed_pages=frozenset(raw.get("failed", ())),
                        unavailable_pages=frozenset(raw.get("unavailable", ())), units=specs)


def run(ctx: JobContext) -> None:
    record = ctx.checkpoint()
    output = parser_output(ctx, record)
    ctx.checkpoint()
    models = ctx.runtime.stores.models
    generation = models.issue_generation(ctx.document_id)
    lease = models.generation_leases.acquire((ctx.document_id, generation), ctx.owner,
                                             ctx.runtime.settings.lease_ttl)
    if lease is None:
        raise RetryLater(make_error("INTERNAL_ERROR", "새 세대의 임대를 얻지 못했습니다."))
    try:
        build = build_model(output, BuildOptions(generation=generation, attempt_id=AttemptId(new_uuid7()),
                                                 title=record.document.title,
                                                 phase=ProcessingPhase.BASIC_PUBLISHED))
    except (ValueError, TypeError) as error:  # parser output that cannot be placed on the source units
        raise DocumentFailed(FailureReason.INTERNAL, make_error("INTERNAL_ERROR", "문서 모델을 만들 수 없습니다.",
                                                                 category=ErrorCategory.INTERNAL),
                             UserAction.CONTACT_OPERATOR) from error
    models.write_generation(ctx.document_id, generation, fencing_token=lease.fencing_token,
                            elements=build.elements, relations=build.relations, source_units=build.source_units,
                            evidence_coverage=build.evidence_coverage, overview=build.overview,
                            model_version=build.model_version)
    models.seal_generation(ctx.document_id, generation, lease.fencing_token)
    models.generation_leases.release((ctx.document_id, generation), lease.fencing_token)
    report = evaluate(build, ctx.runtime.settings.quality)
    result = {"generation": generation, "element_count": len(build.elements),
              "quality_warnings": list(report.warnings), "missing_unit_ratio": report.missing_unit_ratio,
              "failed_region_ratio": report.failed_region_ratio, "source_text_recall": report.source_text_recall}
    ctx.checkpoint()
    if report.held:
        ctx.finish(result | {"held_for_review": True}, phase=ProcessingPhase.HELD_FOR_REVIEW,
                   expected={ProcessingPhase.EXTRACTING}, quality_warnings=list(report.warnings))
        return
    ctx.finish(result, next_jobs=[publish_after(ctx.document_id, ctx.record.job_id, generation, {
        "quality_warnings": list(report.warnings), "relations": bool(build.relations)})])
