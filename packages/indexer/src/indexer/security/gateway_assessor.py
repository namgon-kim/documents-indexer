"""`Assessor` over the model gateway (`TaskType.security_assessment`; contract 1.10, 3.13; plan F-06, F-10).

- The model is decided by the gateway's decision rules with the combined data policy of the document and, for
  query and direct-read assessments, the request. No decidable model → `no_model`, with `request_only` from
  `ModelGateway.request_only_restriction` (a question's own restriction is not the document's failure).
- The request carries the base instructions, then the additional instructions as criteria only, then the
  judgment units of the items (`security.elements.judgment_units`), each whole and judged on its own; the model
  answers the fixed JSON format (`service.AssessmentOutput`) for the units of each call, every output is checked
  by `service.parse_output`, and an item's result is gathered from its units' (#61 review N05).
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
from indexer.model_gateway import ModelCall, ModelGateway
from indexer.model_gateway.gateway import input_too_long
from indexer.security.elements import judgment_units
from indexer.security.service import (
    AssessmentRequest,
    Assessor,
    AssessorReply,
    OutputInvalid,
    item_results,
    parse_output,
)

LOG = logging.getLogger(__name__)

OUTPUT_FORMAT = """Answer with one JSON object only:
{"classification": "general" | "sensitive" | "undetermined", "confidence": number 0-1 | null,
 "items": [{"index": integer, "classification": "general" | "sensitive" | "undetermined", "confidence": number | null}],
 "findings": [{"category": string, "reason": string, "item_indexes": [integer], "confidence": number | null,
               "classification": "general" | "sensitive" | "undetermined" | null}]}
Judge every numbered item on its own content only, never together with other items: `items` holds one entry for
each. A finding names the one item it is about (`item_indexes` holds its index) and, when given, its
`classification` is what that finding alone makes the item: the item's classification is at least as restrictive.
`classification` is the most restrictive of the items. Do not quote the content."""


def _content_text(content: dict[str, Any] | None) -> str:
    return "\n".join(judgment_units(content))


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


# The model's input (#61 review R09, N05): a registered model's `context_tokens` (its context window) bounds what one
# call carries. Tokens are counted as at most one per UTF-8 byte of the content (never fewer than the model counts),
# and the instructions and the output (`max_output_tokens`, else `OUTPUT_RESERVE_TOKENS`) are kept out of it. Calls
# carry whole judgment units, as many as fit; a unit is never cut, so the composition of calls never changes a
# result. A unit larger than one call cannot be judged (`INPUT_TOO_LARGE`, not retried): its item's assessment
# fails, never completed from parts. A provider that refuses a call as too long gets the request again with calls
# at most half that size, down to `MIN_CALL_BYTES`. Without a known context, all units go in one call.
OUTPUT_RESERVE_TOKENS = 4096
MIN_CALL_BYTES = 512
# Implementation error code (contract 3.15): a judgment unit larger than the model's input.
INPUT_TOO_LARGE = "SECURITY_INPUT_TOO_LARGE"
_ORDER = {"general": 0, "undetermined": 1, "sensitive": 2}


def _byte_size(text: str) -> int:
    return len(text.encode("utf-8"))


Unit = tuple[int, str, str]  # (request item index, evidence kind, the unit as the model reads it)


class UnitTooLarge(Exception):
    """A judgment unit larger than one call."""


def _calls(units: list[Unit], budget: int | None) -> list[list[Unit]]:
    """Whole units packed, in order, into calls of at most `budget` bytes (`UnitTooLarge` for one that never fits)."""
    if budget is None:
        return [units]
    calls: list[list[Unit]] = []
    size = 0
    for unit in units:
        length = _byte_size(unit[2]) + 64  # the unit's JSON envelope
        if length > budget:
            raise UnitTooLarge(length)
        if calls and size + length <= budget:
            calls[-1].append(unit)
            size += length
        else:
            calls.append([unit])
            size = length
    return calls


def _gathered(outputs: list[tuple[Any, list[int]]], item_count: int) -> Any:
    """The request's output, from the outputs of its calls (each with the request item index of each of its units).
    Every output is checked by the one rule (`service.parse_output`); one outside the format makes the request's
    output invalid — None, which the service records as a failed assessment (#61 review N01). An item's result is
    the most restrictive of its units' (units are judged on their own), at their lowest confidence; each finding
    stays with the item of its unit (#61 review N05, N08)."""
    results: dict[int, list[tuple[str, float | None]]] = {}
    findings = []
    for raw, indexes in outputs:
        try:
            output = parse_output(raw, len(indexes))
        except OutputInvalid:
            return None
        for local, (classification, confidence) in enumerate(item_results(output, len(indexes))):
            results.setdefault(indexes[local], []).append((str(classification), confidence))
        findings += [{**finding.model_dump(mode="json"), "item_indexes": [indexes[finding.item_indexes[0]]]}
                     for finding in output.findings]
    if sorted(results) != list(range(item_count)):
        return None  # an item without any result
    items = []
    for index in range(item_count):
        found = results[index]
        confidences = [confidence for _, confidence in found]
        items.append({"index": index,
                      "classification": max((value for value, _ in found), key=lambda value: _ORDER[value]),
                      "confidence": None if None in confidences else min(confidences)})
    confidences = [item["confidence"] for item in items]
    return {"classification": max((item["classification"] for item in items), key=lambda value: _ORDER[value]),
            "confidence": None if None in confidences else min(confidences), "items": items, "findings": findings}


def _too_large(request: AssessmentRequest) -> AssessorReply:
    """A judgment unit larger than the model takes: never cut, so not judged (module comment; not retried)."""
    LOG.warning("document %s: a security judgment unit beyond the model's input", request.document_id)
    return AssessorReply(status="failed", error=make_error(
        INPUT_TOO_LARGE, "판별 단위가 판별 모델의 입력 한도를 넘어 판별할 수 없습니다.",
        category=ErrorCategory.LIMIT_EXCEEDED))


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

    def _payload(self, system: str, units: list[Unit]) -> dict[str, Any]:
        items = [{"index": local, "evidence_kind": unit[1], "content": unit[2]} for local, unit in enumerate(units)]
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
        units = [(index, str(item.evidence_kind), unit) for index, item in enumerate(request.items)
                 for unit in judgment_units(item.content)]
        while True:
            try:
                calls = _calls(units, budget)
            except UnitTooLarge:
                return _too_large(request)
            outcome = self._attempt(decision, call, system, calls)
            if outcome[0] == "too_long":
                # the provider refused a call as too long: the request again, each call at most half as large
                # (always smaller than before, so this ends at `MIN_CALL_BYTES`, where a unit is still refused)
                refused = outcome[1]
                smaller = min(refused, budget if budget is not None else refused) // 2
                if smaller < MIN_CALL_BYTES:
                    return _too_large(request)
                budget = smaller
                continue
            if outcome[0] != "done":
                error = outcome[2]
                self._defer(request, error)
                reply = AssessorReply(status="failed", error=_contract_error(error, "보안 판별 모델 호출에 실패했습니다."))
                LOG.warning("document %s: security assessment call failed: %s", request.document_id,
                            reply.error.code)
                return reply
            _, outputs, usage = outcome
            return AssessorReply(status="output", output=_gathered(outputs, len(request.items)), model=usage)

    def _attempt(self, decision, call: ModelCall, system: str, calls: list[list[Unit]]):
        """The calls: ("done", outputs, usage), or ("too_long", the refused call's size, error) / ("failed", 0,
        error) at the first call that gave no result."""
        outputs, usage = [], None
        for group in calls:
            payload = self._payload(system, group)
            try:
                # inside a tool call or a run the time left bounds the request (a query-time assessment, #61 R05)
                result = self._gateway.run(decision, call, lambda adapter, payload=payload: adapter.complete(
                    payload, timeout=model_timeout(self._timeout)))
            except Exception as error:  # noqa: BLE001 - provider failures after the gateway's retries
                if input_too_long(error):
                    return "too_long", sum(_byte_size(unit[2]) for unit in group), error
                return "failed", 0, error
            try:
                content = result.value["choices"][0]["message"]["content"]
                output = json.loads(content) if isinstance(content, str) else content
            except (KeyError, IndexError, TypeError, ValueError):
                output = None  # outside the fixed format: the service records an invalid output as a failure
            outputs.append((output, [unit[0] for unit in group]))
            usage = result.usage
        return "done", outputs, usage
