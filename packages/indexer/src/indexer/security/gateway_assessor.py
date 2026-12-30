"""`Assessor` over the model gateway (`TaskType.security_assessment`; contract 1.10, 3.13; plan F-06, F-10).

- The model is decided by the gateway's decision rules with the combined data policy of the document and, for
  a reprocess, the request. No decidable model → `no_model`, with `request_only` from
  `ModelGateway.request_only_restriction` (a question's own restriction is not the document's failure).
- The request carries the base instructions, then the additional instructions as criteria only, then the items:
  each request item is one assessment target, judged whole — a combination within it is judged — and apart from
  the other targets (#61 review N05-1; below). A target that does not fit in a call by itself is judged by its
  judgment units (3.13): sensitive when one is, failed otherwise. The model answers the fixed JSON format (`service.AssessmentOutput`)
  for the items of each call, and every output is checked by `service.parse_output`.
- Completion and failure are per target (#61 review N10): a call that is refused or fails, or whose output is
  outside the format, fails only the targets it carried, and the reply gives the others' results with each failed
  target's own failure (`AssessorReply.failures`). The service records them per target; for an upload/reprocess
  job attempt that is not the last (`defer_transient`) it leaves a retryable failure to the job retry.
- The right to assess is the caller's (`AssessmentRequest.holds`, #61 review N11, N11-1): asked at every provider
  request itself (after the wait for a provider slot, before every retry), it renews the caller's leases; a target
  whose right is lost is not sent and fails (`right_lost_error`).
- Items without any text (nothing readable) are a failed assessment without a model call: there is nothing to
  send.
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
from indexer.failures import error_of
from indexer.model_gateway import ModelCall, ModelGateway
from indexer.model_gateway.gateway import input_too_long
from indexer.observability import log_event
from indexer.security.service import (
    AssessmentRequest,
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


def items_have_content(items) -> bool:
    """Whether any assessment item carries readable content (nothing readable at upload: none does)."""
    return any(item.content["text"].strip() for item in items)


def _no_content() -> AssessorReply:
    return AssessorReply(status="failed", error=make_error(
        "SECURITY_CONTENT_UNAVAILABLE", "판별할 수 있는 내용을 읽지 못했습니다.", category=ErrorCategory.UNSUPPORTED))


# Targets and calls (#61 review N05-1, N09, N10; the user's decision of 2026-12-10):
# - A target (one request item) is the scope of a judgment: it goes to the model whole, as one numbered item, so a
#   combination within it is judged; a combination across targets is outside the scope.
# - The size of a call is the model's input, never the size of a target. A registered model's `context_tokens`
#   (its context window) shapes the calls: content is counted as at most one token per UTF-8 byte (never fewer than
#   the model counts), and the instructions and the output (`max_output_tokens`, else `OUTPUT_RESERVE_TOKENS`) are
#   kept out of it. Calls carry whole targets, as many as fit; a target larger than that goes in a call of its own.
#   Without a known context, everything goes in one call. The estimate only shapes how targets are packed: whether
#   something fits is the provider's answer (#61 review N09-1).
# - A call the provider refuses as too long is sent again as two calls of its own targets, never changing the other
#   calls.
# - A target refused alone is sent as its judgment units (`AssessmentItem.parts`: paragraphs, table rows; 3.13
#   `document` 방식, 호출), packed and re-sent like targets. One unit `sensitive` makes the target sensitive;
#   otherwise the target fails: with a unit's own failure (a retryable one first, whose retry may still find it
#   sensitive), else because what its units reveal together was not judged (`INPUT_TOO_LARGE`). A judgment unit is
#   never cut; a target without smaller units is just too large.
OUTPUT_RESERVE_TOKENS = 4096
ENVELOPE_BYTES = 64  # one numbered item's JSON envelope in a call
# Implementation error code (contract 3.15): a target larger than the model's input.
INPUT_TOO_LARGE = "SECURITY_INPUT_TOO_LARGE"
_ORDER = {"general": 0, "undetermined": 1, "sensitive": 2}


def _byte_size(text: str) -> int:
    return len(text.encode("utf-8"))


@dataclass(frozen=True)
class _Piece:
    """One numbered item of a call: a target, or one judgment unit of a target that did not fit."""
    item: int  # the request item (target) it is
    kind: str
    text: str
    part: int | None = None  # the judgment unit's position in the target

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
    return [_Piece(index, str(item.evidence_kind), item.content["text"]) for index, item in enumerate(request.items)]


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
    """A call refused as too long, as two smaller calls of its own pieces. None: one piece alone."""
    if len(call) == 1:
        return None
    cut = _cut([piece.size for piece in call])
    return [call[:cut], call[cut:]]


_Judgment = tuple[str, float | None, list[dict[str, Any]]]  # classification, confidence, findings


@dataclass
class _Outcome:
    """What the calls gave for one piece: its judgment or its failure."""
    judged: _Judgment | None = None
    error: Error | None = None


@dataclass
class _Target:
    """What the calls gave for one target: as a whole, or for each judgment unit it was split into."""
    whole: _Outcome = field(default_factory=_Outcome)
    parts: list[_Outcome] = field(default_factory=list)
    lost: bool = False

    def outcome(self, piece: _Piece) -> _Outcome:
        return self.whole if piece.part is None else self.parts[piece.part]

    def result(self, request: AssessmentRequest) -> _Judgment | Error:
        if self.lost:
            return right_lost_error()
        if not self.parts:
            return self.whole.judged if self.whole.judged is not None else self.whole.error
        judged = [part.judged for part in self.parts if part.judged is not None]
        sensitive = [judgment for judgment in judged if judgment[0] == "sensitive"]
        if sensitive:  # as sure as the units that make it sensitive
            confidences = [confidence for _, confidence, _ in sensitive]
            return ("sensitive", None if None in confidences else min(confidences),
                    [finding for _, _, found in judged for finding in found])
        # the cause that left a unit unjudged, a retryable one first; with every unit judged, the target's size
        errors = sorted((part.error for part in self.parts if part.error is not None), key=lambda e: not e.retryable)
        return errors[0] if errors else _too_large(request)

    def partial(self) -> bool:
        """Whether a judgment unit of a split target has no result: the target's content was not all judged."""
        return any(part.judged is None for part in self.parts)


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
    """A target that does not fit in a call and was not judged sensitive by its units (module comment; not
    retried)."""
    log_event(LOG, "a security assessment target is beyond the model's input", logging.WARNING,
              document_id=request.document_id)
    return make_error(INPUT_TOO_LARGE, "판별 대상이 판별 모델의 입력 한도를 넘어 판별할 수 없습니다.",
                      category=ErrorCategory.LIMIT_EXCEEDED)


def _reply(request: AssessmentRequest, targets: list[_Target], usage) -> AssessorReply:
    """The reply: the results of the targets that have one, and each other target's own failure."""
    items, findings, failures, partial = [], [], {}, []
    for index, target in enumerate(targets):
        result = target.result(request)
        if isinstance(result, Error):
            failures[index] = result
            continue
        classification, confidence, found = result
        if target.partial():
            partial.append(index)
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
    return AssessorReply(status="output", output=output, model=usage, failures=failures, partial=frozenset(partial))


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

    def __call__(self, request: AssessmentRequest) -> AssessorReply:
        if not items_have_content(request.items):
            return _no_content()
        call = ModelCall(task_type=TaskType.SECURITY_ASSESSMENT,
                         data_policy=request.request_policy or request.document_policy,
                         source_document_ids=(request.document_id,), phase="processing")
        try:
            decision = self._gateway.decide(call)
        except Exception as error:  # the gateway's decision error (contract 1.10 rules 3-4)
            failure = error_of(error, "보안 판별 모델을 고르지 못했습니다.")
            if request.defer_transient and failure.retryable:  # left to the job retry
                raise
            reply = AssessorReply(status="no_model", error=failure,
                                  request_only=self._gateway.request_only_restriction(call))
            # The operator's trace of a missing security assessment model (documents then wait for approval).
            log_event(LOG, "no security assessment model", logging.WARNING, document_id=request.document_id,
                      error_code=reply.error.code)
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
                # a target whose right is lost is not sent.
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
                        piece, target = pieces[0], targets[pieces[0].item]
                        parts = request.items[piece.item].parts
                        if piece.part is None and len(parts) > 1:
                            target.parts = [_Outcome() for _ in parts]
                            smaller = _calls([_Piece(piece.item, piece.kind, text, number)
                                              for number, text in enumerate(parts)], budget)
                        else:
                            target.outcome(piece).error = _too_large(request)
                    queue.extendleft(reversed(smaller or []))
                    continue
                failure = error_of(error, "보안 판별 모델 호출에 실패했습니다.")
                log_event(LOG, "security assessment call failed", logging.WARNING, document_id=request.document_id,
                          error_code=failure.code)
                for piece in pieces:
                    targets[piece.item].outcome(piece).error = failure
                continue
            pieces = sent
            usage = result.usage or usage
            try:
                content = result.value["choices"][0]["message"]["content"]
                output = parse_output(json.loads(content) if isinstance(content, str) else content, len(pieces))
            except (KeyError, IndexError, TypeError, ValueError, OutputInvalid):
                for piece in pieces:  # outside the fixed format: a failure of the targets of this call only
                    targets[piece.item].outcome(piece).error = output_invalid_error()
                continue
            results = item_results(output, len(pieces))
            for local, piece in enumerate(pieces):
                classification, confidence = results[local]
                findings = [finding.model_dump(mode="json") for finding in output.findings
                            if finding.item_indexes[0] == local]
                targets[piece.item].outcome(piece).judged = (str(classification), confidence, findings)
        return _reply(request, targets, usage)
