"""The layout route of one `extract` attempt (`routes.layout`): the plan's units read one at a time under the job's
control, each result kept as it arrives.

Progress (`JobRecord.progress["layout"]`, written under the fence: only an attempt that held the lease leaves what
the next one reuses): the source digest and the plan (with the pages an answer left unconfirmed, added as units of
their own), the stored result of each unit read (its confirmed pages are kept whatever happens to the others), failed attempts per
unit, the units recorded as failed, the unit being read and since when, the last progress and error, and the calls
the job stopped waiting for. A later attempt (a retry, a resume after a pause, a worker that took over) reads only
the units without a result. A plan made for another source is not reused.

Per unit
- read: its result is stored under the attempt's own key and confirmed in the progress;
- the job has to stop: a pause, an approval hold or a worker shutdown lets the call in flight finish and keep its
  result, and the job parks before the next unit; a deletion or a lost lease ends the wait at once (the result
  could not be kept anyway);
- the parser may still be running it (its timeout, the job's deadline for the call, or an attempt that ended inside
  the call): as for images of Office documents, a request started and not seen completed is not sent again; the unit
  is recorded as failed and a reprocess reads it;
- the parser answered with an error (an invalid or incomplete result, an HTTP error): the attempt is counted; at
  `layout_unit_attempts` a range is split into single pages and a page or image is recorded as failed, so the model
  tells its gap and the other units go on. A refusal that will not change (an image no parser takes, a request the
  gateway rejects) counts as the last attempt. Pages sent again are bounded by `layout_retry_pages`, images by the
  limits of Office image analysis (`parsing.native_documents.MAX_IMAGES*`): images beyond the count are recorded
  as failed when the plan is made, and a request's pages or bytes are reserved as it goes out, together with the
  record that it may have been received, and given back only when the call says it never reached the parser;
- the provider cannot be reached (or the call waited its whole deadline for its turn): the attempt stops and the job
  retries later (`RetryLater`); nothing is counted against the unit;
- no parser can be used: the units not read stay unread (`PARSER_UNAVAILABLE_WARNING`).
Units short of their attempts make the job retry once the other units ran. The job's last attempt does not retry,
whether units failed or the provider was down: it records what is left as failed and builds from what was read,
so the quality gate decides, not the provider's state.

A synchronous parser has no request id, status or cancel: a call left behind may still run there. It is never sent
again, and until it ends it keeps its slot in the provider's concurrency cap (`model_gateway.ProviderLimiter`).
"""
import copy
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import replace
from io import BytesIO
from typing import Any, NamedTuple

from indexer.contract.access import ExtractionProgress, ReadingSummary
from indexer.contract.errors import Error, ErrorCategory, make_error
from indexer.contract.jobs import JobKind
from indexer.contracts import IndexerError
from indexer.ingestion.errors import refused_error
from indexer.ingestion.failures import CallNotSent, CallTimedOut, JobStopped, RetryLater
from indexer.ingestion.formats import NATIVE_FORMATS
from indexer.ingestion.parser_output import UnitSpec
from indexer.ingestion.routes.layout import (
    NO_PARSER_CODES,
    Assembly,
    LayoutUnit,
    assemble,
    error_code,
    plan_units,
    read_unit,
    split,
    unit_input,
)
from indexer.ingestion.routes.local import LocalContent
from indexer.ingestion.routes.native_images import NativeImage, NativeImages, read_native_images
from indexer.ingestion.runtime import document_prefix
from indexer.ingestion.workers.context import ExternalCall, JobContext
from indexer.parsing.native_documents import MAX_IMAGES, MAX_IMAGES_BYTES
from indexer.store.documents.interface import DocumentRecord
from indexer.store.errors import StoreError
from indexer.store.jobs.interface import UNFINISHED, JobRecord

LOG = logging.getLogger("indexer.ingestion.layout")
PROGRESS_KEY = "layout"
EVENT = "document.extraction"
_KEPT_LEFT_BEHIND = 10


class _NoParser(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class _ProviderDown(Exception):
    def __init__(self, error: Error):
        super().__init__(error.code)
        self.error = error


class _CallFailed(Exception):
    """An error raised by the parser call itself (never by the job's own checkpoint or stores)."""


class _UnitFailed(Exception):
    """`final`: not tried again; `unconfirmed`: the parser may still be running the request (never sent again)."""

    def __init__(self, error: Error, *, final: bool, unconfirmed: bool = False):
        super().__init__(error.code)
        self.error, self.final, self.unconfirmed = error, final or unconfirmed, unconfirmed


# Errors after which the parser may still be running the request: as for images of Office documents (a request
# started but not seen completed), it is not sent again; the unit is recorded as failed and reprocessing reads it.
_UNCONFIRMED = frozenset({"DEADLINE_EXCEEDED", "PARSER_SYNC_TIMEOUT", "PROVIDER_TIMEOUT",
                          "REMOTE_SUBMISSION_UNKNOWN"})


def _unsent(error: Exception) -> bool:
    """The call's error says its request never reached the parser (`parsing.contracts.sync_transport_error`)."""
    return isinstance(error, IndexerError) and error.code == "PARSER_CONNECTION_FAILED"


def _classify(error: Exception) -> Exception | None:
    """What an error of the parser call or of the unit's input means for the run (module doc); None: not the
    unit's or the provider's condition (the parser's settings or format), raised as it is."""
    code = error_code(error)
    if code is not None:
        if code in NO_PARSER_CODES:
            return _NoParser(code)
        if code == "DEPENDENCY_UNAVAILABLE":
            return _ProviderDown(error.error)
        return _UnitFailed(error.error, final=code == "INVALID_REQUEST" or not error.error.retryable,
                           unconfirmed=code in _UNCONFIRMED)
    if isinstance(error, IndexerError):
        transient = error.retryable or error.status >= 500
        refused = refused_error(error.code, error.message, retryable=transient)
        if error.code == "PARSER_CONNECTION_FAILED":
            return _ProviderDown(refused)
        if error.code == "PARSER_INPUT_UNSUPPORTED":
            return _UnitFailed(refused, final=True)
        if transient:
            return _UnitFailed(refused, final=False, unconfirmed=error.code in _UNCONFIRMED)
    return None


def extraction_progress(jobs: Sequence[JobRecord]) -> ExtractionProgress | None:
    """`DocumentStatusView.extraction`: the layout progress of the document's latest extraction while it is not
    finished; None when there is none or it ended (its outcome is the phase and the warnings)."""
    latest = next((job for job in reversed(jobs) if job.job.job_kind == JobKind.EXTRACT), None)
    state = (latest.progress or {}).get(PROGRESS_KEY) if latest is not None else None
    if not state or latest.status not in UNFINISHED:
        return None
    return ExtractionProgress.model_validate(summary(state))


class Basis(NamedTuple):
    """The extraction an unprocessed-range reprocess takes over (`unprocessed_basis`)."""
    job_id: str
    generation: int
    state: dict[str, Any]


def unsendable(units: Sequence[Mapping[str, Any]], native: Sequence[Mapping[str, Any]] | None) -> list[str]:
    """The pictures of a plan no call can carry: one the source could not identify (no bytes to give), and — for an
    Office or HWP document (`native` is its pictures' identification) — one identified that the OCR cannot be given
    (`NativeImage.readable`). Who a picture is, whether it can be read and whether it was read are three things; the
    limit on how many are sent applies to the ones that can be read, after these are told apart."""
    readable = {item["digest"] for item in native or () if item.get("readable")}
    return [unit["unit_id"] for unit in units if unit.get("image") is not None
            and (str(unit["image"]).startswith("unidentified-")
                 or (native is not None and unit["image"] not in readable))]


def unprocessed_basis(jobs: Sequence[JobRecord], generation: int | None, source: str) -> Basis | str:
    """The extraction that made the active generation and its stored plan and results (what a reprocess of the
    unprocessed ranges reuses: not the latest job's), or why there is none (`str`, shown to the requester). The source
    has to be the same; a parser change is no reason not to reuse what was read."""
    if generation is None:
        return "활성 세대가 없어 재사용할 파싱 결과가 없습니다."
    made = next((job for job in reversed(jobs) if job.job.job_kind == JobKind.EXTRACT
                 and (job.result or {}).get("generation") == generation), None)
    state = (made.progress or {}).get(PROGRESS_KEY) if made is not None else None
    if not state:
        return "활성 세대를 만든 추출의 파싱 결과가 저장돼 있지 않아 재사용할 수 없습니다."
    if state.get("source") != source:
        return "활성 세대를 만든 추출이 읽은 원본과 지금 원본이 달라 재사용할 수 없습니다."
    return Basis(made.job_id, generation, state)


def lost_pages(state: Mapping[str, Any], objects=None) -> list[int]:
    """Pages an answer reported failed and no answer confirmed: the stored answers are the truth, the plan's own list
    is a copy of what they say (`_read`). A plan stored without it is read from its answers (`objects`)."""
    if "lost_pages" in state or objects is None:
        return list(state.get("lost_pages", ()))
    confirmed: set[int] = set()
    failed: set[int] = set()
    for key in state.get("results", {}).values():
        with objects.get(key) as stream:
            result = json.loads(stream.read())
        confirmed |= set(result.get("confirmed_pages", ()))
        failed |= set(result.get("failed_pages", ()))
    return sorted(failed - confirmed)


def unread_ranges(state: Mapping[str, Any], objects=None) -> tuple[int, int]:
    """(source units the plan left unread, the part of them a reprocess can read). A unit is a page or a picture,
    counted as such (a range of 100 pages unread is 100); the pages an answer reported failed count too. A picture the
    source could not identify has no bytes to send: unread, but nothing a reprocess can read."""
    results = state.get("results", {})
    cannot = set(unsendable(state["units"], state.get("native")))  # identified is not readable
    unread = readable = 0
    for unit in state["units"]:
        if unit["unit_id"] in results:
            continue
        count = len(unit["pages"]) if unit.get("image") is None else 1
        unread += count
        if unit["unit_id"] not in cannot:
            readable += count
    lost = len(lost_pages(state, objects))
    return unread + lost, readable + lost


def reading_summary(jobs: Sequence[JobRecord], generation: int | None, objects=None) -> ReadingSummary | None:
    """`DocumentStatusView.reading`: the calls of the extraction that made the active generation (not the latest one:
    a later reprocess that was not published says nothing of what is searched), as counts. None when that extraction
    called no parser."""
    if generation is None:
        return None
    made = next((job for job in reversed(jobs) if job.job.job_kind == JobKind.EXTRACT
                 and (job.result or {}).get("generation") == generation), None)
    state = (made.progress or {}).get(PROGRESS_KEY) if made is not None else None
    if not state or not state.get("units"):
        return None
    images = [unit for unit in state["units"] if unit.get("image") is not None]

    def counts(units: list[dict[str, Any]]) -> dict[str, int]:
        ids = {unit["unit_id"] for unit in units}
        done, failed = len(ids & set(state.get("results", {}))), len(ids & set(state.get("failed", ())))
        return {"units": len(ids), "done": done, "failed": failed, "waiting": len(ids) - done - failed}
    lost = len(lost_pages(state, objects))  # pages an answer reported failed: unread, with no unit of their own
    unprocessed, readable = unread_ranges(state, objects)
    pages = counts(state["units"])
    pages |= {"units": pages["units"] + lost, "failed": pages["failed"] + lost}
    return ReadingSummary.model_validate({"units": pages, "images": counts(images),
                                          "unprocessed": unprocessed, "reprocessable": readable})


def summary(state: dict[str, Any]) -> dict[str, Any]:
    """Counts of a layout progress (`DocumentStatusView.extraction`, the `document.extraction` event)."""
    units = len(state.get("units", ()))
    done, failed = len(state.get("results", {})), len(state.get("failed", ()))
    running = state.get("running") or {}
    return {"units": units, "done": done, "failed": failed, "waiting": units - done - failed,
            "calling_since": running.get("sent_at"), "last_progress_at": state.get("last_progress_at"),
            "last_error": state.get("last_error")}


class LayoutRun:
    def __init__(self, ctx: JobContext, record: DocumentRecord, specs: list[UnitSpec], content: LocalContent):
        self.ctx, self.record, self.content = ctx, record, content
        self.settings = ctx.runtime.settings
        self.specs = specs
        source = record.document.file.sha256
        found = (ctx.record.progress or {}).get(PROGRESS_KEY)
        # an Office or HWP document is read by its pictures alone: how they are identified is part of the plan, kept
        # with it (their bytes are not: they are taken from the source again when a picture is sent)
        self.images: NativeImages | None = NativeImages() if record.document.format in NATIVE_FORMATS else None
        self._pictures_taken = False
        self._plan_saved = bool(found and found.get("source") == source)
        if found and found.get("source") == source:
            self.state = copy.deepcopy(found)  # changed here, stored only by `_save`
            if self.images is not None:
                self.images.images = [NativeImage.from_json(item) for item in self.state.get("native", ())]
        elif (ctx.payload.get("reprocess") or {}).get("scope") == "unprocessed":
            self.state = self._take_over(source)
        else:
            if self.images is not None:
                with ctx.source_file(record) as path:
                    self.images = read_native_images(path, record.document.format, content)
                self._pictures_taken = True
            units = plan_units(record.document.format, specs, content, self.settings.layout_range_pages, self.images)
            native = [image.to_json() for image in self.images.images] if self.images is not None else None
            unread = unsendable([unit.to_json() for unit in units], native)
            beyond = [unit.unit_id for unit in units if unit.image is not None
                      and unit.unit_id not in unread][MAX_IMAGES:]  # not sent alone
            self.state = {"source": source, "units": [unit.to_json() for unit in units], "results": {},
                          "failures": {}, "failed": unread + beyond, "running": None, "last_progress_at": None,
                          "last_error": None, "left_behind": [], "sent_pages": [], "resent_pages": 0,
                          "image_bytes": 0,
                          **({"native": native} if native is not None else {})}

    def _take_over(self, source: str) -> dict[str, Any]:
        """The plan of a reprocess of the unprocessed ranges (3.12 `scope = unprocessed`): the plan and the stored
        results of the extraction that made the active generation, taken as they are (copied under this job's own
        keys, so they stay as long as this job's results do). What was read is read by no one again; the units without
        a result, and the pages an answer reported failed, are what is read now. Nothing of the earlier failures is
        carried over: no attempt count, no unit recorded as failed. The basis is fixed here, in this job's progress:
        a later attempt keeps it whatever the active generation becomes. When there is none the job is refused: it is
        never turned into a reading of the whole document."""
        ctx, stores = self.ctx, self.ctx.runtime.stores
        generation = stores.publication.generation_state(ctx.document_id)
        basis = unprocessed_basis(stores.jobs.list_for_document(ctx.document_id),
                                  generation.active_generation if generation else None, source)
        if isinstance(basis, str):
            raise IndexerError("CAPABILITY_UNAVAILABLE", basis, 422)
        old = basis.state
        results = {}
        confirmed: set[int] = set()
        failed_pages: set[int] = set()
        for unit_id, key in old.get("results", {}).items():
            with stores.objects.get(key) as stream:
                data = stream.read()
            answer = json.loads(data)
            confirmed |= set(answer.get("confirmed_pages", ()))
            failed_pages |= set(answer.get("failed_pages", ()))
            results[unit_id] = ctx.put_object(
                f"{document_prefix(ctx.document_id)}/raw/{ctx.record.job_id}/attempt-{ctx.fence.fencing_token}/"
                f"{unit_id}.json", BytesIO(data))
        units = copy.deepcopy(old["units"])
        known = {unit["unit_id"] for unit in units}
        for page in sorted(failed_pages - confirmed):  # from the answers themselves
            if any(unit["unit_id"] not in results and unit.get("image") is None and page in unit["pages"]
                   for unit in units):
                continue  # a page unit still to read holds it (a picture drawn on the page reads the picture only)
            covering = next((unit for unit in units if page in unit["pages"] and unit.get("image") is None), None)
            unit_id, number = f"pages-{page}-{page}", 1
            while unit_id in known:
                number += 1
                unit_id = f"pages-{page}-{page}-{number}"
            known.add(unit_id)
            units.append(LayoutUnit(unit_id, (page,), ocr=covering["ocr"] if covering else "auto").to_json())
        if self.images is not None:
            self.images.images = [NativeImage.from_json(item) for item in old.get("native", ())]
        cannot = unsendable(units, old.get("native"))
        failed = [unit_id for unit_id in cannot if unit_id not in results]
        waiting = [unit for unit in units if unit["unit_id"] not in results and unit.get("image") is not None]
        failed += [unit["unit_id"] for unit in waiting if unit["unit_id"] not in failed][MAX_IMAGES:]
        return {"source": source, "units": units, "results": results, "failures": {}, "failed": failed,
                "running": None, "last_progress_at": None, "last_error": None, "left_behind": [], "sent_pages": [],
                "resent_pages": 0, "image_bytes": 0, "lost_pages": [], "reused": sorted(results),
                "basis": {"job_id": basis.job_id, "generation": basis.generation},
                **({"native": old["native"]} if "native" in old else {})}

    @property
    def fresh(self) -> int:
        """Pages and pictures this job got confirmed itself, beyond the results it took over."""
        return self.state.get("fresh", 0)

    # --- state ---

    def _units(self) -> list[LayoutUnit]:
        return [LayoutUnit.from_json(item) for item in self.state["units"]]

    def _now(self) -> str:
        return self.ctx.runtime.clock().isoformat()

    def _save(self) -> None:
        self.ctx.update_progress({PROGRESS_KEY: copy.deepcopy(self.state)})
        self.ctx.runtime.stores.documents.append_event(self.ctx.document_id, EVENT, summary(self.state))

    def _left_behind(self, unit: LayoutUnit, reason: str) -> None:
        running = self.state["running"] or {}
        self.state["left_behind"] = (self.state["left_behind"] + [
            {"unit_id": unit.unit_id, "since": running.get("since"), "until": self._now(), "reason": reason}
        ])[-_KEPT_LEFT_BEHIND:]
        self.state["running"] = None
        LOG.warning("document %s: stopped waiting for layout unit %s (%s); the parser may still be running it",
                    self.ctx.document_id, unit.unit_id, reason)

    # --- one unit ---

    def _pictures(self, path) -> NativeImages | None:
        """The bytes of the pictures of an Office or HWP document: kept from the plan's reading, or taken from the
        source again when the plan was restored. Pictures that were identified are the plan's, never new ones."""
        if self.images is not None and not self._pictures_taken:
            # the bytes of the pictures still to be read now: the limits apply to these, not to the ones read before
            cannot = set(unsendable([unit.to_json() for unit in self._units()],
                                    [image.to_json() for image in self.images.images]))
            pending = [unit.image for unit in self._units() if unit.image is not None and not self._settled(unit)
                       and unit.unit_id not in cannot][:MAX_IMAGES]
            self.images.data = read_native_images(path, self.record.document.format, self.content, pending).data
            self._pictures_taken = True
        return self.images

    def _read(self, unit: LayoutUnit, path) -> None:
        """Send the unit and keep its result (raises `_UnitFailed`, `_ProviderDown`, `_NoParser`, `JobStopped`)."""
        try:
            data, suffix = unit_input(path, self.record.document.format, unit, self._pictures(path))
        except IndexerError as error:  # the source part cannot be taken out or sent
            classified = _classify(error)
            if classified is None:
                raise
            raise classified from error
        self._within_limits(unit, data)
        deadline = self.settings.layout_call_deadline_seconds
        timeout = min(self.settings.parser_timeout_seconds or deadline, deadline)
        gateway, document = self.ctx.runtime.gateway, self.ctx.processing_document(self.record)

        def operation(call: ExternalCall) -> dict[str, Any]:
            try:
                return read_unit(gateway, document, unit, data, suffix, timeout_seconds=timeout, call=call)
            except Exception as error:
                raise _CallFailed() from error

        before = (self.state["sent_pages"], self.state["resent_pages"], self.state["image_bytes"])

        def sending() -> None:  # recorded before the request goes out: a crash after it never resends it, and its
            self.state["running"].update(sent=True, sent_at=self._now())  # pages or bytes stay counted
            self._count(unit, data)
            self._save()

        call = ExternalCall()
        self.state["running"] = {"unit_id": unit.unit_id, "since": self._now(), "sent": False}
        self._save()
        try:
            result = self.ctx.await_call(operation, call, deadline_seconds=deadline, on_sending=sending)
        except JobStopped:  # a stop before the send (it was withdrawn), or a deletion
            if not call.sent:
                self.state["running"] = None
                try:
                    self._save()
                except StoreError:
                    pass  # deleted or the lease is gone: nothing to keep
            raise
        except CallNotSent:  # it waited its whole deadline for its turn: sent again later, nothing counted
            self.state["running"] = None
            raise _ProviderDown(make_error("DEPENDENCY_UNAVAILABLE",
                                           "파서가 다른 요청을 처리하고 있어 보내지 못했습니다.")) from None
        except CallTimedOut:
            self._left_behind(unit, "deadline")
            raise _UnitFailed(make_error("DEADLINE_EXCEEDED", "파서가 정한 시간 안에 응답하지 않았습니다."),
                              final=True, unconfirmed=True) from None
        except _CallFailed as failed:  # the call ended with its own error
            error = failed.__cause__
            if call.sent and _unsent(error):  # it never reached the parser: its reservation is given back
                self.state["sent_pages"], self.state["resent_pages"], self.state["image_bytes"] = before
            self.state["running"] = None
            classified = _classify(error)
            if classified is None:
                self._save()
                raise error from None
            raise classified from error
        key = self.ctx.put_object(
            f"{document_prefix(self.ctx.document_id)}/raw/{self.ctx.record.job_id}/attempt-"
            f"{self.ctx.fence.fencing_token}/{unit.unit_id}.json",
            BytesIO(json.dumps(result, ensure_ascii=False, sort_keys=True).encode()))
        self.state["results"][unit.unit_id] = key
        # what this job newly got confirmed (pages an answer vouches for, or a picture read): a reprocess that got
        # none leaves the active generation as it is
        self.state["fresh"] = self.state.get("fresh", 0) + (1 if unit.image is not None
                                                            else len(result.get("confirmed_pages", ())))
        self.state["lost_pages"] = sorted((set(self.state.get("lost_pages", ())) - set(result.get("confirmed_pages", ())))
                                          | set(result.get("failed_pages", ())))
        self.state["running"], self.state["last_progress_at"] = None, self._now()
        self._read_again(unit, result.get("unconfirmed_pages", ()))
        try:
            self._save()
        except StoreError:
            self.ctx.runtime.stores.objects.delete(key)  # this attempt's own key: nobody else references it
            raise

    def _read_again(self, unit: LayoutUnit, pages) -> None:
        """Pages an answer left unconfirmed become units of their own, right after it: the pages it confirmed are
        kept, only these are read again (each with its own attempts)."""
        known = {item["unit_id"] for item in self.state["units"]}
        position = next(index for index, item in enumerate(self.state["units"]) if item["unit_id"] == unit.unit_id)
        again = []
        for part in split(LayoutUnit(unit.unit_id, tuple(pages), ocr=unit.ocr)):
            unit_id, number = part.unit_id, 1
            while unit_id in known:  # a page read once already on its own keeps that unit; this one is new
                number += 1
                unit_id = f"{part.unit_id}-{number}"
            known.add(unit_id)
            again.append(replace(part, unit_id=unit_id).to_json())
        self.state["units"][position + 1:position + 1] = again

    def _within_limits(self, unit: LayoutUnit, data: bytes) -> None:
        """The limits on what one extraction sends, checked before the unit is queued: pages sent again after
        failures (`layout_retry_pages`) and the bytes of all images (`MAX_IMAGES_BYTES`). Over a limit the unit is
        recorded as failed, unsent."""
        if unit.image is not None:
            if self.state["image_bytes"] + len(data) > MAX_IMAGES_BYTES:
                raise _UnitFailed(make_error("PARSER_INPUT_UNSUPPORTED", "그림 합계 크기가 분석 한도를 넘었습니다.",
                                             category=ErrorCategory.UNSUPPORTED), final=True)
            return
        again = set(unit.pages) & set(self.state["sent_pages"])
        if again and self.state["resent_pages"] + len(again) > self.settings.layout_retry_pages:
            raise _UnitFailed(make_error("PARSER_PAGE_LIMIT", "다시 읽을 수 있는 쪽 수를 넘었습니다.",
                                         category=ErrorCategory.LIMIT_EXCEEDED), final=True)

    def _count(self, unit: LayoutUnit, data: bytes) -> None:
        """Reserve a request's pages or image bytes against the limits as it goes out (given back only when the call
        says it never reached the parser)."""
        if unit.image is not None:
            self.state["image_bytes"] += len(data)
            return
        sent = set(self.state["sent_pages"])
        self.state["resent_pages"] += len(set(unit.pages) & sent)
        self.state["sent_pages"] = sorted(sent | set(unit.pages))

    def _fail(self, unit: LayoutUnit, failure: _UnitFailed) -> None:
        failures = self.state["failures"]
        count = failures.pop(unit.unit_id, 0) + 1
        self.state["running"], self.state["last_error"] = None, failure.error.code
        LOG.warning("document %s: layout unit %s failed (attempt %s): %s", self.ctx.document_id, unit.unit_id, count,
                    failure.error.code)
        if failure.final or count >= self.settings.layout_unit_attempts:
            if len(unit.pages) > 1 and unit.image is None and not failure.unconfirmed:
                position = next(index for index, item in enumerate(self.state["units"])
                                if item["unit_id"] == unit.unit_id)
                self.state["units"][position:position + 1] = [part.to_json() for part in split(unit)]
            else:
                self.state["failed"].append(unit.unit_id)
        else:
            failures[unit.unit_id] = count
        self._save()

    # --- the run ---

    def _settled(self, unit: LayoutUnit) -> bool:
        return unit.unit_id in self.state["results"] or unit.unit_id in self.state["failed"]

    def run(self) -> tuple[Assembly, str | None]:
        """The assembled reading of the document, and the cause when no parser could be used."""
        no_parser = "NO_GATEWAY" if self.ctx.runtime.gateway is None else None
        if not self._plan_saved:
            # the plan and what it leaves unread are kept whether or not a parser is ever called: the status and the
            # list of documents with unprocessed ranges are read from it
            self._save()
            self._plan_saved = True
        tried: set[str] = set()
        last_failure: Error | None = None
        # The job's last attempt builds from what was read: what is left is recorded as failed, whatever the cause.
        last = self.settings.retry.next_available_at(self.ctx.record.job.attempt_count,
                                                     self.ctx.runtime.clock()) is None
        if running := self.state["running"]:  # an earlier attempt ended inside a call (a lost lease, a crash)
            if running.get("sent"):  # the parser may still be running it: not sent again
                self.state["failed"].append(running["unit_id"])
                self.state["last_error"] = "REMOTE_SUBMISSION_UNKNOWN"
            self.state["running"] = None
            self._save()
        if no_parser is None and any(not self._settled(unit) for unit in self._units()):
            with self.ctx.source_file(self.record) as path:
                while (unit := next((item for item in self._units()
                                     if not self._settled(item) and item.unit_id not in tried), None)) is not None:
                    tried.add(unit.unit_id)
                    self.ctx.checkpoint()
                    try:
                        self._read(unit, path)
                    except _NoParser as stop:
                        no_parser = stop.code
                        self.state["running"], self.state["last_error"] = None, stop.code
                        self._save()
                        break
                    except _ProviderDown as down:  # nothing counted against the unit: the provider is the cause
                        self.state["running"], self.state["last_error"] = None, down.error.code
                        last_failure = down.error
                        if not last:
                            self._save()
                            raise RetryLater(down.error) from down
                        break
                    except _UnitFailed as failure:
                        last_failure = failure.error
                        self._fail(unit, failure)
        pending = [unit for unit in self._units() if not self._settled(unit)]
        if pending and no_parser is None:
            if not last:  # the units short of their attempts are read again after the backoff
                raise RetryLater((last_failure or make_error("DEPENDENCY_UNAVAILABLE", "문서 일부를 읽지 못했습니다."))
                                 .model_copy(update={"retryable": True}))
            self.state["failed"] += [unit.unit_id for unit in pending]
            self._save()
        done = {}
        for unit_id, key in self.state["results"].items():
            with self.ctx.runtime.stores.objects.get(key) as stream:
                done[unit_id] = json.loads(stream.read())
        return assemble(self.content, self.specs, self._units(), done, self.state["failed"], self.images), no_parser
