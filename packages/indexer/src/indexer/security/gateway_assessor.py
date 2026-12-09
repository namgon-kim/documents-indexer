"""`Assessor` over the model gateway (`TaskType.security_assessment`; contract 1.10, 3.13; plan F-06, F-10).

- The model is decided by the gateway's decision rules with the combined data policy of the document and, for
  query and direct-read assessments, the request. No decidable model → `no_model`, with `request_only` from
  `ModelGateway.request_only_restriction` (a question's own restriction is not the document's failure).
- The request carries the base instructions, then the additional instructions as criteria only, then the
  items; the model must answer the fixed JSON format (`service.AssessmentOutput`), which the service checks.
- A call failure after the gateway's retries is a final `failed` reply (for upload and reprocess the service
  records it and the approval table makes it `pending`; a query-time one is not recorded), except for a request
  with `defer_transient` (an upload/reprocess job attempt that is not the last): a retryable error is raised to
  the job, which retries it (3.13, 3.12). Inside a tool call or a run the request takes at most the time left
  (`deadline.model_timeout`).
- `require_content`: items without any content (nothing readable at upload) are a failed assessment without a
  model call, since there is nothing to send.
"""
import json
import logging
from collections.abc import Callable
from typing import Any

from indexer.contract.errors import Error, ErrorCategory, make_error
from indexer.contract.model_refs import TaskType
from indexer.deadline import model_timeout
from indexer.embedding_input import split_text_ranges
from indexer.model_gateway import ModelCall, ModelGateway
from indexer.model_gateway.gateway import input_too_long
from indexer.security.service import AssessmentRequest, Assessor, AssessorReply

LOG = logging.getLogger(__name__)

OUTPUT_FORMAT = """Answer with one JSON object only:
{"classification": "general" | "sensitive" | "undetermined", "confidence": number 0-1 | null,
 "findings": [{"category": string, "reason": string, "item_indexes": [integer, ...], "confidence": number | null}]}
`item_indexes` point at the numbered items. Do not quote the content."""


def _content_text(content: dict[str, Any] | None) -> str:
    if not content:
        return ""
    if "cells" in content:
        return "\n".join(f"{address}: {value}" for address, value in content["cells"])
    return "\n".join(str(content[key]) for key in ("markup", "text") if content.get(key))


def items_have_content(items) -> bool:
    """Whether any assessment item carries readable content (nothing readable at upload: none does)."""
    return any(_content_text(item.content).strip() for item in items)


def _has_content(request: AssessmentRequest) -> bool:
    return items_have_content(request.items)


def _no_content() -> AssessorReply:
    return AssessorReply(status="failed", error=make_error(
        "SECURITY_CONTENT_UNAVAILABLE", "판별할 수 있는 내용을 읽지 못했습니다.", category=ErrorCategory.UNSUPPORTED))


def require_content(assessor: Assessor) -> Assessor:
    def assess(request: AssessmentRequest) -> AssessorReply:
        return assessor(request) if _has_content(request) else _no_content()
    return assess


def _contract_error(error: Exception, fallback: str) -> Error:
    found = getattr(error, "error", None)
    return found if isinstance(found, Error) else make_error("DEPENDENCY_UNAVAILABLE", fallback)


# The model's input (#61 review R09): a registered model's `context_tokens` (its context window) bounds what one call
# carries. Tokens are counted as at most one per UTF-8 byte of the content (never fewer than the model counts), and
# the instructions and the output (`max_output_tokens`, else `OUTPUT_RESERVE_TOKENS`) are kept out of it. A request
# larger than that is split into calls: items whole while they fit, an item larger than one call into consecutive
# parts at line and word boundaries — nothing is cut off. A provider that still refuses a call as too long gets
# it again in halves, down to `MIN_CALL_BYTES`. The replies are combined: the most restrictive classification,
# every finding (pointing at the request's items), the lowest confidence; one call without a result fails all.
OUTPUT_RESERVE_TOKENS = 4096
MIN_CALL_BYTES = 512
_ORDER = {"general": 0, "undetermined": 1, "sensitive": 2}


def _byte_size(text: str) -> int:
    return len(text.encode("utf-8"))


def _pieces(index: int, text: str, budget: int | None) -> list[tuple[int, str]]:
    """(request item index, content) parts of one item, each at most `budget` bytes: lines whole while they fit,
    a longer line at word boundaries (`embedding_input.split_text_ranges`)."""
    if budget is None or _byte_size(text) <= budget:
        return [(index, text)]
    parts, current = [], ""
    for line in text.split("\n"):
        pieces = [line] if _byte_size(line) <= budget else [
            piece for piece, _, _ in split_text_ranges(line, max_bytes=budget)]
        for piece in pieces:
            joined = f"{current}\n{piece}" if current else piece
            if current and _byte_size(joined) > budget:
                parts.append((index, current))
                joined = piece
            current = joined
    if current:
        parts.append((index, current))
    return parts


def _calls(pieces: list[tuple[int, str, str]], budget: int | None) -> list[list[tuple[int, str, str]]]:
    """Consecutive (item index, evidence kind, content) pieces packed into calls of at most `budget` bytes."""
    if budget is None:
        return [pieces]
    calls: list[list[tuple[int, str, str]]] = []
    size = 0
    for piece in pieces:
        length = _byte_size(piece[2]) + 64  # the item's JSON envelope
        if calls and size + length <= budget:
            calls[-1].append(piece)
            size += length
        else:
            calls.append([piece])
            size = length
    return calls


def _combined(outputs: list[tuple[Any, list[int]]]) -> Any:
    """One output of the fixed format from the outputs of several calls (each with the request item index of each
    of its items), or None when any of them is outside the format (the service records that as a failure)."""
    classification, confidences, findings = "general", [], []
    for output, indexes in outputs:
        if not isinstance(output, dict) or output.get("classification") not in _ORDER \
                or not isinstance(output.get("findings"), list):
            return None
        if _ORDER[output["classification"]] > _ORDER[classification]:
            classification = output["classification"]
        confidences.append(output.get("confidence"))
        for finding in output["findings"]:
            local = finding.get("item_indexes") if isinstance(finding, dict) else None
            if not isinstance(local, list) or not all(isinstance(i, int) and 0 <= i < len(indexes) for i in local):
                return None
            findings.append({**finding, "item_indexes": sorted({indexes[i] for i in local})})
    known = [value for value in confidences if isinstance(value, (int, float))]
    return {"classification": classification,
            "confidence": min(known) if known and len(known) == len(confidences) else None, "findings": findings}


class GatewayAssessor:
    def __init__(self, gateway: ModelGateway, *, timeout_seconds: float = 120.0,
                 payload_options: Callable[[], dict[str, Any]] | None = None):
        self._gateway, self._timeout = gateway, timeout_seconds
        self._options = payload_options or (lambda: {"response_format": {"type": "json_object"}})

    @staticmethod
    def _system(request: AssessmentRequest) -> str:
        system = request.base_instructions.text
        if request.additional_instructions:
            system += "\n\n[Additional criteria]\n" + request.additional_instructions
        return system + "\n\n" + OUTPUT_FORMAT

    def _payload(self, system: str, pieces: list[tuple[int, str, str]]) -> dict[str, Any]:
        items = [{"index": local, "evidence_kind": kind, "content": content}
                 for local, (_, kind, content) in enumerate(pieces)]
        return {"messages": [{"role": "system", "content": system},
                             {"role": "user", "content": json.dumps({"items": items}, ensure_ascii=False)}],
                **self._options()}

    @staticmethod
    def _budget(decision, system: str) -> int | None:
        """Content bytes one call may carry (module comment), or None when the model's context is not known."""
        settings = getattr(getattr(decision, "model", None), "settings", None) or {}
        tokens = settings.get("context_tokens")
        if not tokens:
            return None
        reserve = int(settings.get("max_output_tokens") or OUTPUT_RESERVE_TOKENS)
        return max(MIN_CALL_BYTES, int(tokens) - reserve - _byte_size(system) - 256)

    @staticmethod
    def _defer(request: AssessmentRequest, error: Exception) -> None:
        """Raise a retryable error to the job when the request leaves transient errors to the job retry."""
        if request.defer_transient and _contract_error(error, "").retryable:
            raise error

    def __call__(self, request: AssessmentRequest) -> AssessorReply:
        if not _has_content(request):
            return _no_content()
        call = ModelCall(task_type=TaskType.SECURITY_ASSESSMENT,
                         data_policy=request.request_policy or request.document_policy,
                         source_document_ids=(request.document_id,),
                         phase="processing" if request.trigger in ("upload", "reprocess") else "request")
        try:
            decision = self._gateway.decide(call)
        except Exception as error:  # noqa: BLE001 - the gateway's decision error (contract 1.10 rules 3-4)
            self._defer(request, error)
            reply = AssessorReply(status="no_model", error=_contract_error(error, "보안 판별 모델을 고르지 못했습니다."),
                                  request_only=self._gateway.request_only_restriction(call))
            # The operator's trace of a missing security assessment model (documents then wait for approval).
            LOG.warning("document %s: no security assessment model: %s", request.document_id, reply.error.code)
            return reply
        system = self._system(request)
        budget = self._budget(decision, system)
        pieces = [(index, str(item.evidence_kind), part) for index, item in enumerate(request.items)
                  for _, part in _pieces(index, _content_text(item.content), budget)]
        outputs, usage = [], None
        pending = [(group, budget) for group in _calls(pieces, budget)]
        while pending:
            group, size = pending.pop(0)
            payload = self._payload(system, group)
            try:
                # inside a tool call or a run the time left bounds the request (a query-time assessment, #61 R05)
                result = self._gateway.run(decision, call, lambda adapter, payload=payload: adapter.complete(
                    payload, timeout=model_timeout(self._timeout)))
            except Exception as error:  # noqa: BLE001 - provider failures after the gateway's retries
                current = size or sum(_byte_size(content) for _, _, content in group)
                if input_too_long(error) and current // 2 >= MIN_CALL_BYTES:
                    # the provider refused the call as too long: the same content again in halves (module comment)
                    half = current // 2
                    again = [(index, kind, part) for index, kind, content in group
                             for _, part in _pieces(index, content, half)]
                    pending[:0] = [(smaller, half) for smaller in _calls(again, half)]
                    continue
                self._defer(request, error)
                reply = AssessorReply(status="failed", error=_contract_error(error, "보안 판별 모델 호출에 실패했습니다."))
                LOG.warning("document %s: security assessment call failed: %s", request.document_id,
                            reply.error.code)
                return reply
            try:
                content = result.value["choices"][0]["message"]["content"]
                output = json.loads(content) if isinstance(content, str) else content
            except (KeyError, IndexError, TypeError, ValueError):
                output = None  # outside the fixed format: the service records an invalid output as a failure
            outputs.append((output, [index for index, _, _ in group]))
            usage = result.usage
        whole = len(outputs) == 1 and len(pieces) == len(request.items)  # one call with every item whole
        output = outputs[0][0] if whole else _combined(outputs)
        return AssessorReply(status="output", output=output, model=usage)
