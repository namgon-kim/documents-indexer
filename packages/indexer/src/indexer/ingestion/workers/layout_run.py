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
- no model can be used for a reader: its units stay unread, and each such reader is warned of by its own code
  (`UNAVAILABLE_WARNINGS`).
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
from indexer.contract.documents import DocumentFormat, reading_format
from indexer.contract.errors import Error, ErrorCategory, make_error
from indexer.contract.jobs import JobKind
from indexer.contracts import IndexerError
from indexer.ingestion import page_ocr as page_ocr_setting
from indexer.ingestion.conversion import content_identity
from indexer.ingestion.errors import IngestionError, refused_error
from indexer.ingestion.failures import CallNotSent, CallTimedOut, JobStopped, RetryLater
from indexer.ingestion.formats import NATIVE_FORMATS
from indexer.ingestion.parser_output import UnitSpec
from indexer.ingestion.routes.layout import (
    LAYOUT_UNAVAILABLE_WARNING,
    NO_PARSER_CODES,
    OCR_UNAVAILABLE_WARNING,
    Assembly,
    InputUnreadable,
    LayoutUnit,
    assemble,
    error_code,
    is_unidentified,
    plan_units,
    read_unit,
    split,
    unit_input,
    unplaced_pages,
)
from indexer.ingestion.routes.local import LocalContent
from indexer.ingestion.routes.native_images import (
    NativeImage,
    NativeImages,
    PicturesUnavailable,
    fetch,
    identify,
)
from indexer.ingestion.runtime import document_prefix
from indexer.ingestion.workers.context import ExternalCall, JobContext
from indexer.observability import log_event
from indexer.parsing.native_documents import MAX_IMAGES, MAX_IMAGES_BYTES
from indexer.store.documents.interface import DocumentRecord
from indexer.store.errors import StoreError
from indexer.store.jobs.interface import UNFINISHED, JobRecord

LOG = logging.getLogger("indexer.ingestion.layout")
PROGRESS_KEY = "layout"
EVENT = "document.extraction"
_KEPT_LEFT_BEHIND = 10
_BATCH = 20  # pictures whose bytes are obtained at a time
PARSER, OCR = "parser", "ocr"  # the two readers of a unit (`LayoutRun._reader`)
# The warning of a reader whose units stay unread because no model of it can be used.
UNAVAILABLE_WARNINGS = {PARSER: LAYOUT_UNAVAILABLE_WARNING, OCR: OCR_UNAVAILABLE_WARNING}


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
        if error.code in NO_PARSER_CODES:
            return _NoParser(error.code)
        transient = error.retryable or error.status >= 500
        refused = refused_error(error.code, error.message, retryable=transient)
        if error.code == "PARSER_CONNECTION_FAILED":
            return _ProviderDown(refused)
        if error.code in {"PARSER_INPUT_UNSUPPORTED", "PARSER_REQUEST_REJECTED"}:  # this unit's input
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


def _active_extraction(jobs: Sequence[JobRecord], generation: int):
    """The extraction that made the active generation and its stored plan, with what later reprocesses of it that
    published nothing found out about the source's own bytes (a picture they found cannot be given to the OCR): that
    is a fact about the same source, whether or not it brought content to publish, and what is asked of the
    unprocessed ranges afterwards has to know it. None when there is no such extraction or it kept no plan."""
    made = next((job for job in reversed(jobs) if job.job.job_kind == JobKind.EXTRACT
                 and (job.result or {}).get("generation") == generation), None)
    state = (made.progress or {}).get(PROGRESS_KEY) if made is not None else None
    if not state:
        return made, None
    for job in jobs:  # in the order they ran
        later = (job.progress or {}).get(PROGRESS_KEY) or {}
        if not (job.job.job_kind == JobKind.EXTRACT and (job.result or {}).get("unchanged")
                and (later.get("basis") or {}).get("generation") == generation
                and later.get("source") == state.get("source")):
            continue
        results = state.get("results", {})
        if "native" in later:
            # that reprocess identified the source's pictures again: its plan of pictures, and what it found of the
            # bytes of each, replace the earlier identification (an `image-x0` it could not identify then is the
            # picture it names now), while what was read stays
            state = {**state, "units": later["units"], "native": later["native"]}
        known = {unit["unit_id"] for unit in state["units"]}
        state = {**state, "unreadable": {unit: why for unit, why in {**state.get("unreadable", {}),
                                                                      **later.get("unreadable", {})}.items()
                                         if unit in known and unit not in results}}
    return made, state


def unprocessed_basis(jobs: Sequence[JobRecord], generation: int | None, source: str) -> Basis | str:
    """The extraction that made the active generation and its stored plan and results (what a reprocess of the
    unprocessed ranges reuses: not the latest job's), or why there is none (`str`, shown to the requester). The source
    has to be the same; a parser change is no reason not to reuse what was read."""
    if generation is None:
        return "활성 세대가 없어 재사용할 파싱 결과가 없습니다."
    made, state = _active_extraction(jobs, generation)
    if not state:
        return "활성 세대를 만든 추출의 파싱 결과가 저장돼 있지 않아 재사용할 수 없습니다."
    if state.get("source") != source:
        return "활성 세대를 만든 추출이 읽은 원본과 지금 원본이 달라 재사용할 수 없습니다."
    return Basis(made.job_id, generation, state)


def unread_readers(state: Mapping[str, Any]) -> set[str]:
    """Which readers the units left unread need (`PARSER` for pages and for pages an answer reported failed, `OCR` for
    images): what a reprocess of the unprocessed ranges asks of the gateway."""
    results, unreadable = state.get("results", {}), state.get("unreadable", {})
    readers = {OCR if LayoutUnit.from_json(unit).reader_kind == "ocr" else PARSER for unit in state["units"]
               if unit["unit_id"] not in results and unit["unit_id"] not in unreadable}
    return readers | ({PARSER} if state["lost_pages"] else set())


def unread_ranges(state: Mapping[str, Any]) -> tuple[int, int]:
    """(source units the plan left unread, the part of them a reprocess can read). A unit is a page or a picture,
    counted as such (a range of 100 pages unread is 100); the pages an answer reported failed count too. What the
    plan recorded as unreadable — a picture the source does not identify, or whose bytes the OCR cannot be given —
    is unread and not something a reprocess can read; a unit that failed, or was only not tried, is both."""
    results, unreadable = state.get("results", {}), state.get("unreadable", {})
    unread = readable = 0
    for unit in state["units"]:
        if unit["unit_id"] in results:
            continue
        count = len(unit["pages"]) if unit.get("image") is None else 1
        unread += count
        if unit["unit_id"] not in unreadable:
            readable += count
    lost = len(state["lost_pages"])
    return unread + lost, readable + lost


def reading_summary(jobs: Sequence[JobRecord], generation: int | None) -> ReadingSummary | None:
    """`DocumentStatusView.reading`: the calls of the extraction that made the active generation (not the latest one:
    a later reprocess that was not published says nothing of what is searched), as counts. None when that extraction
    had no page reading and no picture to read."""
    if generation is None:
        return None
    state = _active_extraction(jobs, generation)[1]
    if not state or not (state.get("units") or state.get("page_ocr")):
        return None
    images = [unit for unit in state["units"] if LayoutUnit.from_json(unit).reader_kind == "ocr"]
    models, absent = state.get("models", {}), state.get("no_model", {})

    def counts(units: list[dict[str, Any]]) -> dict[str, int]:
        ids = {unit["unit_id"] for unit in units}
        done = len(ids & set(state.get("results", {})))
        failed = len(ids & (set(state.get("failed", ())) | set(state.get("unreadable", {}))))
        return {"units": len(ids), "done": done, "failed": failed, "waiting": len(ids) - done - failed}
    lost = len(state["lost_pages"])  # pages an answer reported failed: unread, with no unit of their own
    unprocessed, readable = unread_ranges(state)
    pages = counts(state["units"])
    pages |= {"units": pages["units"] + lost, "failed": pages["failed"] + lost}
    deferred = sum(1 for unit in images if unit["unit_id"] not in state.get("results", {})
                   and unit["unit_id"] not in state.get("failed", ()) and unit["unit_id"] not in
                   state.get("unreadable", {})) if OCR in absent else 0
    reason = None if not deferred else ("external_denied" if absent[OCR] == "EXTERNAL_PROCESSING_DISABLED"
                                        else "no_model")
    applied = state.get("page_ocr")
    return ReadingSummary.model_validate({
        "units": pages, "images": counts(images), "unprocessed": unprocessed, "reprocessable": readable,
        "unplaced_pages": len(state.get("unplaced_pages", ())),
        "page_ocr": ({"whole_document": applied["whole_document"]["value"],
                      "ocr": applied["ocr"]["value"], "dpi": applied["dpi"]["value"],
                      "basis": {"whole_document": applied["whole_document"]["basis"],
                                "ocr": applied["ocr"]["basis"], "dpi": applied["dpi"]["basis"]},
                      "parser": models.get(PARSER)} if applied else None),
        "image_ocr": {"model": models.get(OCR), "deferred": deferred, "reason": reason} if images else None})


def summary(state: dict[str, Any]) -> dict[str, Any]:
    """Counts of a layout progress (`DocumentStatusView.extraction`, the `document.extraction` event)."""
    units = len(state.get("units", ()))
    done, failed = len(state.get("results", {})), len(state.get("failed", ())) + len(state.get("unreadable", {}))
    running = state.get("running") or {}
    return {"units": units, "done": done, "failed": failed, "waiting": units - done - failed,
            "calling_since": running.get("sent_at"), "last_progress_at": state.get("last_progress_at"),
            "last_error": state.get("last_error")}


class LayoutRun:
    def __init__(self, ctx: JobContext, record: DocumentRecord, specs: list[UnitSpec], content: LocalContent):
        self.ctx, self.record, self.content = ctx, record, content
        self.settings = ctx.runtime.settings
        self.specs = specs
        source = content_identity(record.document)
        found = (ctx.record.progress or {}).get(PROGRESS_KEY)
        # an Office or HWP document is read by its pictures alone: how they are identified is part of the plan, kept
        # with it (their bytes are not: they are taken from the source again when a picture is sent)
        self.images: NativeImages | None = NativeImages() if reading_format(record.document.format) in NATIVE_FORMATS else None
        self._pictures_taken = False
        self._plan_saved = bool(found and found.get("source") == source)
        # The OCR of the page reading in force (contract 2.4): fixed with the plan, kept in it, and the same for every
        # read of the extraction; a reprocess of the unprocessed ranges keeps the one the plan was made under
        gateway = ctx.runtime.gateway
        self.page_ocr = page_ocr_setting.effective(record.document, ctx.payload,
                                                   page_ocr_setting.operator_default(gateway))
        if found and found.get("source") == source:
            self.page_ocr = page_ocr_setting.Applied.from_json(found["page_ocr"]) if found.get("page_ocr") else None
        elif (ctx.payload.get("reprocess") or {}).get("scope") != "unprocessed":
            self._check_page_ocr()
        if found and found.get("source") == source:
            self.state = copy.deepcopy(found)  # changed here, stored only by `_save`
            if self.images is not None:
                self.images.images = [NativeImage.from_json(item) for item in self.state.get("native", ())]
        elif (ctx.payload.get("reprocess") or {}).get("scope") == "unprocessed":
            self.state = self._take_over(source)
            stored = self.state.get("page_ocr")
            self.page_ocr = page_ocr_setting.Applied.from_json(stored) if stored else None
        elif (taken := self._inherit(source)) is not None:
            self.state = taken
        else:
            units, identified, unidentified = self._identify(plan_units)
            self.state = {"source": source, "units": [unit.to_json() for unit in units], "results": {},
                          "page_ocr": self.page_ocr.to_json() if self.page_ocr is not None else None,
                          "unplaced_pages": self._unplaced(),
                          "failures": {}, "failed": [] if identified else unidentified, "running": None,
                          "last_progress_at": None, "last_error": None, "left_behind": [], "sent_pages": [],
                          "resent_pages": 0, "image_bytes": 0, "images_sent": 0, "lost_pages": [],
                          "unreadable": {unit_id: "unidentified" for unit_id in unidentified} if identified else {},
                          **({"native": [image.to_json() for image in self.images.images]}
                             if self.images is not None else {})}

    def _unplaced(self) -> list[int]:
        """Pages with a picture only the whole-document parser could read, when it is not the one reading."""
        if reading_format(self.record.document.format) != DocumentFormat.PDF or (self.page_ocr is not None
                                                                  and self.page_ocr.whole_document):
            return []
        return sorted(unplaced_pages(self.specs, self.content))

    def _check_page_ocr(self) -> None:
        """The OCR in force must be one the parser the document uses now can take (2.4): planned as it is, never turned
        into another one (a parser changed since the request is `CAPABILITY_UNAVAILABLE`)."""
        try:
            page_ocr_setting.check(self.ctx.runtime.gateway, self.ctx.processing_document(self.record), self.page_ocr)
        except IngestionError as error:
            raise IndexerError(error.error.code, error.error.message, 422) from error

    def _last_attempt(self) -> bool:
        return self.settings.retry.next_available_at(self.ctx.record.job.attempt_count,
                                                     self.ctx.runtime.clock()) is None

    def _identify(self, plan) -> tuple[list[LayoutUnit], bool, list[str]]:
        """The plan's units, with the pictures of an Office or HWP document identified (`routes.native_images`):
        (units, whether the identification was made, ids of the units whose picture the source did not identify).
        When the source cannot be read now the identification is not made — not made negative: the attempt is tried
        again, and only the job's last attempt plans the pictures not identified as failed (a reprocess identifies them
        again), never as unreadable."""
        record, content = self.record, self.content
        identified = True
        if self.images is not None:
            try:
                with self.ctx.source_file(record) as path:
                    self.images = NativeImages(identify(path, reading_format(record.document.format), content))
            except PicturesUnavailable as error:
                if not self._last_attempt():
                    raise RetryLater(make_error("DEPENDENCY_UNAVAILABLE", "원본에서 그림을 확인하지 못했습니다.",
                                                category=ErrorCategory.UNAVAILABLE)) from error
                identified = False
                self.images = NativeImages(self._sha_identified(content))
        units = plan(reading_format(record.document.format), self.specs, content, self.settings.layout_range_pages, self.images,
                     self.page_ocr)
        return units, identified, [unit.unit_id for unit in units if is_unidentified(unit)]

    @staticmethod
    def _sha_identified(content: LocalContent) -> list[NativeImage]:
        """What the local reading alone identifies: the pictures it names by their content."""
        from indexer.ingestion.routes.native_images import local_images

        found: dict[str, NativeImage] = {}
        for item in local_images(content):
            reference = str(item.get("_source_ref") or "")
            if reference.startswith("sha256:") and item.get("_image_bytes") is not None:
                found.setdefault(reference, NativeImage(reference, reference.removeprefix("sha256:"),
                                                        item.get("_image_format") or "", item["_image_bytes"]))
        return list(found.values())

    def _inherit(self, source: str) -> dict[str, Any] | None:
        """The plan and confirmed results of the waiting extraction this one replaced (3.16 `payload.takeover`), so
        nothing already read is paid for twice: only for the same source and the same page OCR. A request sent and not
        seen completed is not sent again (its unit is failed, as for an interrupted attempt); earlier failures are not
        carried over. None when there is nothing to take over."""
        previous = self.ctx.payload.get("takeover")
        job = self.ctx.runtime.stores.jobs.get(previous) if previous else None
        old = (job.progress or {}).get(PROGRESS_KEY) if job is not None else None
        if not old or old.get("source") != source or old.get("page_ocr") != (
                self.page_ocr.to_json() if self.page_ocr is not None else None):
            return None
        results = {}
        for unit_id, key in old.get("results", {}).items():
            try:
                with self.ctx.runtime.stores.objects.get(key) as stream:
                    data = stream.read()
            except StoreError as error:
                if error.code != "RESOURCE_NOT_FOUND":
                    raise
                continue  # gone: that unit is read again
            results[unit_id] = self.ctx.put_object(
                f"{document_prefix(self.ctx.document_id)}/raw/{self.ctx.record.job_id}/attempt-"
                f"{self.ctx.fence.fencing_token}/{unit_id}.json", BytesIO(data))
        running = old.get("running") or {}
        unconfirmed = {running["unit_id"]} if running.get("sent") else set()
        unconfirmed |= {item["unit_id"] for item in old.get("left_behind", ())}
        if self.images is not None:
            self.images.images = [NativeImage.from_json(item) for item in old.get("native", ())]
        return {**copy.deepcopy(old), "results": results, "failures": {}, "running": None,
                "failed": sorted(unconfirmed - set(results)), "last_error": None, "sent_pages": [],
                "resent_pages": 0, "image_bytes": 0, "images_sent": 0,
                **({"models": dict(old["models"])} if "models" in old else {})}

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
            try:
                with stores.objects.get(key) as stream:
                    data = stream.read()
            except StoreError as error:
                if error.code != "RESOURCE_NOT_FOUND":
                    raise
                # the record names a result the store no longer holds: nothing to reuse, and the whole document is
                # not read in its place (3.12); the active generation stays
                raise IndexerError("CAPABILITY_UNAVAILABLE", "저장된 판독 결과가 없어 재사용할 수 없습니다.", 422) from error
            answer = json.loads(data)
            confirmed |= set(answer.get("confirmed_pages", ()))
            failed_pages |= set(answer.get("failed_pages", ()))
            results[unit_id] = ctx.put_object(
                f"{document_prefix(ctx.document_id)}/raw/{ctx.record.job_id}/attempt-{ctx.fence.fencing_token}/"
                f"{unit_id}.json", BytesIO(data))
        # the models that read what is taken over are in the stored answers (each carries its `model`): what this job
        # reads adds to them, it does not replace them
        models = dict(old.get("models", {}))
        for unit in old["units"]:
            if unit["unit_id"] in results:
                with stores.objects.get(results[unit["unit_id"]]) as stream:
                    models[OCR if LayoutUnit.from_json(unit).reader_kind == "ocr" else PARSER] = \
                        json.load(stream)["model"]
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
            units.append(LayoutUnit(unit_id, (page,), ocr=covering["ocr"] if covering else "auto",
                                    dpi=covering.get("dpi") if covering else None).to_json())
        unreadable = {unit_id: why for unit_id, why in old.get("unreadable", {}).items()
                      if why != "unidentified"}  # of the source's own bytes: not a failure to carry or to drop
        native = None
        if self.images is not None:
            # the pictures of this reading of the source are identified again (by reference, never by the order of an
            # earlier reading), and the plan of the earlier extraction keeps its units and results by digest: what the
            # source holds now and the plan did not know becomes a unit, the unidentified ones are told afresh
            try:
                with ctx.source_file(self.record) as path:
                    self.images = NativeImages(identify(path, reading_format(self.record.document.format), self.content))
            except PicturesUnavailable as error:
                raise RetryLater(make_error("DEPENDENCY_UNAVAILABLE", "원본에서 그림을 확인하지 못했습니다.",
                                            category=ErrorCategory.UNAVAILABLE)) from error
            current = plan_units(reading_format(self.record.document.format), self.specs, self.content,
                                 self.settings.layout_range_pages, self.images, self.page_ocr)
            units = [unit for unit in units if not str(unit.get("image") or "").startswith("unidentified-")]
            known = {unit["unit_id"] for unit in units}
            for unit in current:
                if unit.unit_id not in known:
                    units.append(unit.to_json())
                if is_unidentified(unit):
                    unreadable[unit.unit_id] = "unidentified"
            native = [image.to_json() for image in self.images.images]
        return {"source": source, "units": units, "results": results, "failures": {}, "failed": [],
                "running": None, "last_progress_at": None, "last_error": None, "left_behind": [], "sent_pages": [],
                "resent_pages": 0, "image_bytes": 0, "images_sent": 0, "lost_pages": [], "reused": sorted(results),
                "unreadable": unreadable, "basis": {"job_id": basis.job_id, "generation": basis.generation},
                "page_ocr": old.get("page_ocr"), "unplaced_pages": old.get("unplaced_pages", []), "models": models,
                **({"native": native} if native is not None else {})}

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
        log_event(LOG, "stopped waiting for a layout unit; the parser may still be running it", logging.WARNING,
                  document_id=self.ctx.document_id, unit_id=unit.unit_id, reason=reason)

    # --- one unit ---

    def _picture_input(self, unit: LayoutUnit, path) -> None:
        """Obtain the bytes of the picture of an Office or HWP document that is about to be read, from the source as it
        is: this one and the next ones in the plan's order that are still to be read (a few at a time, within the
        limits on what is held). The order is the plan's, so what is held is what is read. A source that cannot be read
        now is `PICTURE_BYTES_UNAVAILABLE`: the attempt's, tried again."""
        if self.images is None or unit.image in self.images.data or unit.image in self.images.oversize:
            return
        # the picture about to be read first, then the ones after it in the plan's order, within what is held at once
        batch = [unit.image] + [item.image for item in self._units() if item.image is not None
                                and item.image != unit.image and not self._settled(item)
                                and not is_unidentified(item)][:_BATCH - 1]
        try:
            self.images.data, self.images.oversize = fetch(path, reading_format(self.record.document.format), batch)
        except PicturesUnavailable as error:
            raise IndexerError("PICTURE_BYTES_UNAVAILABLE", "원본에서 그림을 꺼내지 못했습니다.", 503,
                               retryable=True) from error

    def _read(self, unit: LayoutUnit, path) -> None:
        """Send the unit and keep its result (raises `_UnitFailed`, `_ProviderDown`, `_NoParser`, `JobStopped`)."""
        if unit.image is not None and self.state["images_sent"] >= MAX_IMAGES:
            # the limit is on the pictures sent, after the ones that cannot be sent were told apart on their bytes
            raise _UnitFailed(make_error("PARSER_IMAGE_LIMIT", "한 번에 읽을 수 있는 그림 수를 넘었습니다.",
                                         category=ErrorCategory.LIMIT_EXCEEDED), final=True)
        try:
            if unit.image is not None and self.images is not None:
                self._picture_input(unit, path)
                if unit.image in self.images.oversize:  # the source gave it; it is over the size of one picture
                    raise InputUnreadable("한 장의 크기 한도를 넘는 그림입니다.")
            data, suffix = unit_input(path, reading_format(self.record.document.format), unit, self.images)
        except InputUnreadable as error:  # a property of the source's bytes: recorded as such, no call, no failure
            self.state["unreadable"][unit.unit_id] = error.message
            self.state["running"] = None
            log_event(LOG, "layout unit cannot be given to the OCR", document_id=self.ctx.document_id,
                      unit_id=unit.unit_id, reason=error.message)
            self._save()
            return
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
                return read_unit(gateway, document, unit, data, suffix, timeout_seconds=timeout, call=call,
                                 page_ocr=self.page_ocr)
            except Exception as error:
                raise _CallFailed() from error

        before = (self.state["sent_pages"], self.state["resent_pages"], self.state["image_bytes"],
                  self.state.get("images_sent", 0))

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
                                           "모델 API가 다른 요청을 처리하고 있어 보내지 못했습니다.")) from None
        except CallTimedOut:
            self._left_behind(unit, "deadline")
            raise _UnitFailed(make_error("DEADLINE_EXCEEDED", "모델 API가 정한 시간 안에 응답하지 않았습니다."),
                              final=True, unconfirmed=True) from None
        except _CallFailed as failed:  # the call ended with its own error
            error = failed.__cause__
            if call.sent and _unsent(error):  # it never reached the parser: its reservation is given back
                (self.state["sent_pages"], self.state["resent_pages"], self.state["image_bytes"],
                 self.state["images_sent"]) = before  # one reservation, given back whole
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
        self.state["lost_pages"] = sorted((set(self.state["lost_pages"]) - set(result.get("confirmed_pages", ())))
                                          | set(result.get("failed_pages", ())))
        self.state["running"], self.state["last_progress_at"] = None, self._now()
        self.state.setdefault("models", {})[self._reader(unit)] = result["model"]  # the model that read (ModelUsage)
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
        for part in split(LayoutUnit(unit.unit_id, tuple(pages), ocr=unit.ocr, dpi=unit.dpi)):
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
            self.state["images_sent"] = self.state.get("images_sent", 0) + 1
            return
        sent = set(self.state["sent_pages"])
        self.state["resent_pages"] += len(set(unit.pages) & sent)
        self.state["sent_pages"] = sorted(sent | set(unit.pages))

    def _fail(self, unit: LayoutUnit, failure: _UnitFailed) -> None:
        failures = self.state["failures"]
        count = failures.pop(unit.unit_id, 0) + 1
        self.state["running"], self.state["last_error"] = None, failure.error.code
        log_event(LOG, "layout unit failed", logging.WARNING, document_id=self.ctx.document_id, unit_id=unit.unit_id,
                  attempt=count, error_code=failure.error.code)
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
        return (unit.unit_id in self.state["results"] or unit.unit_id in self.state["failed"]
                or unit.unit_id in self.state.get("unreadable", {}))

    @staticmethod
    def _reader(unit: LayoutUnit) -> str:
        """Which registered model reads the unit: the document parser reads pages, the OCR model reads images (the two
        are decided apart; one cannot be used for the other's units)."""
        return OCR if unit.reader_kind == "ocr" else PARSER

    def provenance(self) -> dict[str, Any] | None:
        """What the generation records of how its pages and images were read (contract 2.4): the OCR in force with the
        source of each value, and the models that read (None for a document with no page reading and no picture
        read)."""
        models, applied = self.state.get("models") or {}, self.state.get("page_ocr")
        found: dict[str, Any] = {}
        if applied:
            found["page_ocr"] = {**applied, "parser": models.get(PARSER)}  # contract 2.4 `page_ocr` of the extract result
        if models.get(OCR):
            found["image_ocr"] = {"model": models[OCR]}
        return found or None

    def run(self) -> tuple[Assembly, dict[str, str]]:
        """The assembled reading of the document, and, for each reader that left units unread because no model of it
        could be used, the cause. Which reader could not be used, and why, is kept in the progress (`no_model`),
        where the status reads it."""
        absent: dict[str, str] = {} if self.ctx.runtime.gateway is not None else {PARSER: "NO_GATEWAY", OCR: "NO_GATEWAY"}
        self.state["no_model"] = absent
        if not self._plan_saved:
            # the plan and what it leaves unread are kept whether or not a parser is ever called: the status and the
            # list of documents with unprocessed ranges are read from it
            self._save()
            self._plan_saved = True
        tried: set[str] = set()
        last_failure: Error | None = None
        # The job's last attempt builds from what was read: what is left is recorded as failed, whatever the cause.
        last = self._last_attempt()
        if running := self.state["running"]:  # an earlier attempt ended inside a call (a lost lease, a crash)
            if running.get("sent"):  # the parser may still be running it: not sent again
                self.state["failed"].append(running["unit_id"])
                self.state["last_error"] = "REMOTE_SUBMISSION_UNKNOWN"
            self.state["running"] = None
            self._save()
        if any(not self._settled(unit) and self._reader(unit) not in absent for unit in self._units()):
            with self.ctx.source_file(self.record) as path:
                while (unit := next((item for item in self._units()
                                     if not self._settled(item) and item.unit_id not in tried
                                     and self._reader(item) not in absent), None)) is not None:
                    tried.add(unit.unit_id)
                    self.ctx.checkpoint()
                    try:
                        self._read(unit, path)
                    except _NoParser as stop:  # that reader cannot be used: its units stay unread, the other's go on
                        absent[self._reader(unit)] = stop.code
                        self.state["running"], self.state["last_error"] = None, stop.code
                        self._save()
                        continue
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
        pending = [unit for unit in self._units() if not self._settled(unit) and self._reader(unit) not in absent]
        if pending:
            if not last:  # the units short of their attempts are read again after the backoff
                raise RetryLater((last_failure or make_error("DEPENDENCY_UNAVAILABLE", "문서 일부를 읽지 못했습니다."))
                                 .model_copy(update={"retryable": True}))
            self.state["failed"] += [unit.unit_id for unit in pending]
            self._save()
        done = {}
        for unit_id, key in self.state["results"].items():
            with self.ctx.runtime.stores.objects.get(key) as stream:
                done[unit_id] = json.loads(stream.read())
        waiting = {self._reader(unit) for unit in self._units() if not self._settled(unit)}
        missing = {reader: absent[reader] for reader in UNAVAILABLE_WARNINGS if reader in waiting and reader in absent}
        return assemble(self.content, self.specs, self._units(), done,
                        [*self.state["failed"], *self.state.get("unreadable", {})], self.images,
                        self.page_ocr is not None and self.page_ocr.force), missing
