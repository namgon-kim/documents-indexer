"""`Assessor` over the model gateway (`TaskType.security_assessment`; contract 1.10, 3.13; plan F-06, F-10).

- The model is decided by the gateway's decision rules with the combined data policy of the document and, for
  query and direct-read assessments, the request. No decidable model → `no_model`, with `request_only` from
  `ModelGateway.request_only_restriction` (a question's own restriction is not the document's failure).
- The request carries the base instructions, then the additional instructions as criteria only, then the items:
  each request item is one assessment target, judged whole — a combination within it is judged — and apart from
  the other targets (#61 review N05-1; below). The model answers the fixed JSON format (`service.AssessmentOutput`)
  for the items of each call, and every output is checked by `service.parse_output`.
- Completion and failure are per target (#61 review N10): a call that is refused or fails, or whose output is
  outside the format, fails only the targets it carried, and the reply gives the others' results with each failed
  target's own failure (`AssessorReply.failures`). The service records them per target; for an upload/reprocess
  job attempt that is not the last (`defer_transient`) it leaves a retryable failure to the job retry. Inside a
  tool call or a run a call takes at most the time left (`deadline.model_timeout`).
- The right to assess is the caller's (`AssessmentRequest.holds`, #61 review N11, N11-1): asked at every provider
  request itself (after the wait for a provider slot, before every retry), it renews the caller's leases; a target
  whose right is lost is not sent and fails (`right_lost_error`).
- `require_content`: items without any content (nothing readable at upload) are a failed assessment without a
  model call, since there is nothing to send.
"""
import json
import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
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
    output_invalid_error,
    parse_output,
    right_lost_error,
)

LOG = logging.getLogger(__name__)

OUTPUT_FORMAT = """Answer with one JSON object only:
{"classification": "general" | "sensitive" | "undetermined", "confidence": number 0-1 | null,
 "items": [{"index": integer, "classification": "general" | "sensitive" | "undetermined", "confidence": number | null}],
 "findings": [{"category": string, "reason": string, "item_indexes": [integer], "confidence": number | null,
               "classification": "general" | "sensitive" | "undetermined" | null}]}
Judge every numbered item as a whole: what its parts reveal together counts. Judge each item apart from the other
items: `items` holds one entry for each. A finding names the one item it is about (`item_indexes` holds its index)
and, when given, its `classification` is what that finding makes the item: the item's classification is at least
as restrictive. `classification` is the most restrictive of the items. Do not quote the content."""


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


# Targets, judgment units and calls (#61 review N05-1, N09, N10; the user's decision of 2026-12-10):
# - A target (one request item) is the scope of a judgment: it goes to the model whole, as one numbered item, so a
#   combination within it is judged; a combination across targets is outside the scope.
# - The size of a call is the model's input, never the size of a target. A registered model's `context_tokens`
#   (its context window) shapes the calls: content is counted as at most one token per UTF-8 byte (never fewer than
#   the model counts), and the instructions and the output (`max_output_tokens`, else `OUTPUT_RESERVE_TOKENS`) are
#   kept out of it. Calls carry whole targets, as many as fit; a target larger than that goes whole in a call of
#   its own. Without a known context, everything goes in one call. The estimate only shapes how targets are packed,
#   never a target: whether something fits is the provider's answer (#61 review N09-1).
# - A call the provider refuses as too long is sent again as smaller calls of its own content only, never changing
#   the other calls: its targets in two calls, or its one target (or part) in two parts of whole judgment units
#   (`security.elements.judgment_units`: a table block's rows, each with its headers); a unit is never cut. A unit
#   is too large (`INPUT_TOO_LARGE`, not retried) only when a call holding that unit alone is refused.
# - A target judged in parts: the combination across its parts was not judged. A part judged `sensitive` settles
#   the target as `sensitive` (a combination can only be more restrictive); otherwise the target fails —
#   `COMBINATION_UNCONFIRMED` (not retried) when every part was judged, else the failure of a part — so a target is
#   never settled less restrictive than its scope's judgment would be.
OUTPUT_RESERVE_TOKENS = 4096
ENVELOPE_BYTES = 64  # one numbered item's JSON envelope in a call
# Implementation error codes (contract 3.15): a judgment unit larger than the model's input; a target carried in
# parts none of which is sensitive, whose combination across its parts was not judged.
INPUT_TOO_LARGE = "SECURITY_INPUT_TOO_LARGE"
COMBINATION_UNCONFIRMED = "SECURITY_COMBINATION_UNCONFIRMED"
_ORDER = {"general": 0, "undetermined": 1, "sensitive": 2}


def _byte_size(text: str) -> int:
    return len(text.encode("utf-8"))


@dataclass(frozen=True)
class _Piece:
    """One numbered item of a call: a whole target (`whole`) or a part of one — whole judgment units, in order."""
    item: int  # the request item (target) it belongs to
    kind: str
    units: tuple[str, ...]
    whole: bool

    @property
    def text(self) -> str:
        return "\n".join(self.units)

    @property
    def size(self) -> int:
        return _byte_size(self.text) + ENVELOPE_BYTES


def _cut(sizes: list[int]) -> int:
    """Where to cut a sequence of at least two things into two of about equal size (the second's first index)."""
    total, running = sum(sizes), 0
    for index, size in enumerate(sizes[:-1]):
        running += size
        if running * 2 >= total:
            return index + 1
    return len(sizes) - 1


def _pieces(request: AssessmentRequest) -> list[_Piece]:
    """Every target whole (module comment): only a provider's refusal makes it parts (`_smaller`)."""
    return [_Piece(index, str(item.evidence_kind), tuple(judgment_units(item.content)), True)
            for index, item in enumerate(request.items)]


def _calls(pieces: list[_Piece], budget: int | None) -> list[list[_Piece]]:
    """Pieces packed, in order, into calls of at most `budget` bytes (a larger piece: a call of its own)."""
    if budget is None:
        return [pieces] if pieces else []
    calls: list[list[_Piece]] = []
    size = 0
    for piece in pieces:
        if calls and size + piece.size <= budget:
            calls[-1].append(piece)
            size += piece.size
        else:
            calls.append([piece])
            size = piece.size
    return calls


def _smaller(call: list[_Piece]) -> list[list[_Piece]] | None:
    """A call refused as too long, as two smaller calls of its own content (module comment): its pieces split in two,
    or its one piece in two parts (a whole target then is judged in parts). None: one unit alone."""
    if len(call) > 1:
        cut = _cut([piece.size for piece in call])
        return [call[:cut], call[cut:]]
    [piece] = call
    if len(piece.units) == 1:
        return None
    cut = _cut([_byte_size(unit) for unit in piece.units])
    return [[_Piece(piece.item, piece.kind, piece.units[:cut], False)],
            [_Piece(piece.item, piece.kind, piece.units[cut:], False)]]


@dataclass
class _Target:
    """What the calls gave for one target: its judged pieces (classification, confidence, findings) and failures."""
    judged: list[tuple[_Piece, str, float | None, list[dict[str, Any]]]] = field(default_factory=list)
    errors: list[Error] = field(default_factory=list)
    lost: bool = False

    def result(self) -> tuple[str, float | None, list[dict[str, Any]]] | Error:
        """The target's result or failure (module comment)."""
        if self.lost:
            return right_lost_error()
        whole = [judged for judged in self.judged if judged[0].whole]
        if whole:
            _, classification, confidence, findings = whole[0]
            return classification, confidence, findings
        sensitive = [judged for judged in self.judged if judged[1] == "sensitive"]
        if sensitive:  # any part sensitive: so is the target, as surely as its surest part says
            confidences = [confidence for _, _, confidence, _ in sensitive if confidence is not None]
            return ("sensitive", max(confidences) if confidences else None,
                    [finding for judged in self.judged for finding in judged[3]])
        if self.errors:
            return self.errors[0]
        return make_error(COMBINATION_UNCONFIRMED, "판별 대상이 판별 모델의 한 번 입력보다 커서 나눠 판별했고, 나눈 조각 "
                          "사이의 결합은 확인하지 못했습니다.", category=ErrorCategory.LIMIT_EXCEEDED)


class _RightLost(Exception):
    """Every target of a call lost its right before the provider request (the request is not made)."""


class _RightUnchecked(Exception):
    """Renewing the caller's right failed (`cause`): raised to the caller, never taken for a provider failure."""

    def __init__(self, cause: Exception):
        super().__init__(str(cause))
        self.cause = cause


def _renew(request: AssessmentRequest, targets: list[_Target]) -> None:
    """Renew the caller's right (`AssessmentRequest.holds`) and mark the targets whose right is lost."""
    if request.holds is None:
        return
    held = set(request.holds())
    for index, target in enumerate(targets):
        target.lost = target.lost or index not in held


def _too_large(request: AssessmentRequest) -> Error:
    """A judgment unit the provider refuses even alone: never cut, so not judged (module comment; not retried)."""
    LOG.warning("document %s: a security judgment unit beyond the model's input", request.document_id)
    return make_error(INPUT_TOO_LARGE, "판별 단위가 판별 모델의 입력 한도를 넘어 판별할 수 없습니다.",
                      category=ErrorCategory.LIMIT_EXCEEDED)


def _reply(targets: list[_Target], usage) -> AssessorReply:
    """The reply: the results of the targets that have one, and each other target's own failure."""
    items, findings, failures = [], [], {}
    for index, target in enumerate(targets):
        result = target.result()
        if isinstance(result, Error):
            failures[index] = result
            continue
        classification, confidence, found = result
        items.append({"index": index, "classification": classification, "confidence": confidence})
        findings += [{**finding, "item_indexes": [index]} for finding in found]
    if not items:
        errors = list(failures.values())
        if all(error == errors[0] for error in errors):  # no target has a result, all for one reason
            return AssessorReply(status="failed", error=errors[0], model=usage)
        return AssessorReply(status="output", model=usage, failures=failures)
    confidences = [item["confidence"] for item in items]
    output = {"classification": max((item["classification"] for item in items), key=_ORDER.__getitem__),
              "confidence": None if None in confidences else min(confidences), "items": items,
              "findings": findings}
    return AssessorReply(status="output", output=output, model=usage, failures=failures)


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

    def _payload(self, system: str, call: list[_Piece]) -> dict[str, Any]:
        items = [{"index": local, "evidence_kind": piece.kind, "content": piece.text}
                 for local, piece in enumerate(call)]
        return {"messages": [{"role": "system", "content": system},
                             {"role": "user", "content": json.dumps({"items": items}, ensure_ascii=False)}],
                **self._options()}

    @staticmethod
    def _budget(decision, system: str) -> int | None:
        """Content bytes one call is planned to carry (module comment), or None when the model's context is not
        known."""
        settings = getattr(getattr(decision, "model", None), "settings", None) or {}
        tokens = settings.get("context_tokens")
        if not tokens:
            return None
        reserve = int(settings.get("max_output_tokens") or OUTPUT_RESERVE_TOKENS)
        return max(ENVELOPE_BYTES + 1, int(tokens) - reserve - _byte_size(system) - 256)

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
        targets = [_Target() for _ in request.items]
        queue = deque(_calls(_pieces(request), budget))
        usage = None
        while queue:
            pieces = [piece for piece in queue.popleft() if not targets[piece.item].lost]
            if not pieces:
                continue
            sent: list[_Piece] = []

            def operation(adapter, pieces=pieces, sent=sent):
                # The caller's right is renewed and checked at each provider request itself — after the wait for a
                # provider slot and before every retry (#61 review N11, N11-1) — so a request never outlives it and
                # a target whose right is lost is not sent. Inside a tool call or a run the time left bounds the
                # request (a query-time assessment, #61 R05).
                try:
                    _renew(request, targets)
                except Exception as error:  # the caller's own failure (its store), never the provider's
                    raise _RightUnchecked(error) from error
                sent[:] = [piece for piece in pieces if not targets[piece.item].lost]
                if not sent:
                    raise _RightLost()
                return adapter.complete(self._payload(system, sent), timeout=model_timeout(self._timeout))

            try:
                result = self._gateway.run(decision, call, operation)
            except _RightLost:
                continue
            except _RightUnchecked as unchecked:
                raise unchecked.cause from None  # e.g. the store is unreachable: the caller's error, as it is
            except Exception as error:  # noqa: BLE001 - provider failures after the gateway's retries
                # what the last request carried (none made: what was to be sent), less targets lost meanwhile
                pieces = [piece for piece in sent or pieces if not targets[piece.item].lost]
                if not pieces:
                    continue
                if input_too_long(error):
                    smaller = _smaller(pieces)
                    if smaller is None:
                        targets[pieces[0].item].errors.append(_too_large(request))
                    else:
                        queue.extendleft(reversed(smaller))
                    continue
                failure = _contract_error(error, "보안 판별 모델 호출에 실패했습니다.")
                LOG.warning("document %s: security assessment call failed: %s", request.document_id, failure.code)
                for piece in pieces:
                    targets[piece.item].errors.append(failure)
                continue
            pieces = sent
            usage = result.usage or usage
            try:
                content = result.value["choices"][0]["message"]["content"]
                output = parse_output(json.loads(content) if isinstance(content, str) else content, len(pieces))
            except (KeyError, IndexError, TypeError, ValueError, OutputInvalid):
                for piece in pieces:  # outside the fixed format: a failure of the targets of this call only
                    targets[piece.item].errors.append(output_invalid_error())
                continue
            results = item_results(output, len(pieces))
            for local, piece in enumerate(pieces):
                classification, confidence = results[local]
                findings = [finding.model_dump(mode="json") for finding in output.findings
                            if finding.item_indexes[0] == local]
                targets[piece.item].judged.append((piece, str(classification), confidence, findings))
        return _reply(targets, usage)
