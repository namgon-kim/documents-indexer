"""Ingestion worlds over memory and PostgreSQL stores with a fake assessor and fake parser (no real providers)."""
import io
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from types import SimpleNamespace

from docx import Document as DocxDocument
from indexer.contract.common import Actor, RequestContext
from indexer.contract.errors import ErrorCategory, make_error
from indexer.contract.jobs import JobKind
from indexer.contract.model_registry import PageOcrSupport
from indexer.ingestion.assembly import Ingestion, assemble, memory_stores, postgres_stores
from indexer.ingestion.quality import QualityPolicy
from indexer.ingestion.runtime import IngestionSettings
from indexer.ingestion.upload import UploadRequest
from indexer.model_gateway.gateway import ModelGateway
from indexer.model_gateway.policy import store_document_policies
from indexer.parsing.contracts import ParseResult
from indexer.search.vector_index import QdrantVectorIndex
from indexer.security import AssessorReply, BaseInstructions
from indexer.security.gateway_assessor import items_have_content
from indexer.store.lease import RetryPolicy
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from tests.support.faults import FakeClock
from tests.support.models import ModelWorld, make_world
from tests.support.qdrant import qdrant_space
from tests.support.stores import postgres_database

MAX_JOBS = 100  # far above what any test world queues
USER = Actor(actor_type="user", user_id="u1", role="user")
OTHER = Actor(actor_type="user", user_id="u2", role="user")
ADMIN = Actor(actor_type="user", user_id="admin", role="admin")
BASE = BaseInstructions(version="base-1", text="(base instructions)")
SETTINGS = IngestionSettings(quality=QualityPolicy(0.5, 0.5, "hold_for_review"),
                             retry=RetryPolicy(base_delay=timedelta(seconds=1), max_attempts=3),
                             lease_ttl=timedelta(minutes=5), control_poll_seconds=0.01)


def context(actor: Actor = USER, *, collections=("c1",), policy="allowed") -> RequestContext:
    return RequestContext.model_validate({
        "actor": actor.to_contract(),
        "access_scope": {"collection_ids": list(collections), "scope_version": "s1"},
        "data_policy": {"external_transfer": policy, "policy_version": "p1"}})


def marked_output(request, marked) -> dict:
    """A fake model output judging each request item on its own: `sensitive` (with a finding) when `marked(item)`,
    else `general` — the format of `security.service.AssessmentOutput`."""
    flags = [bool(marked(item)) for item in request.items]
    return {"classification": "sensitive" if any(flags) else "general", "confidence": 0.9,
            "items": [{"index": index, "classification": "sensitive" if flag else "general", "confidence": 0.9}
                      for index, flag in enumerate(flags)],
            "findings": [{"category": "confidential", "reason": "marker", "item_indexes": [index]}
                         for index, flag in enumerate(flags) if flag]}


class KeywordAssessor:
    """Fake F-06 assessor: an item is `sensitive` when it contains a marker word, else `general`; counts calls."""

    def __init__(self, marker: str = "기밀"):
        self.marker, self.calls = marker, []

    def __call__(self, request):
        if not items_have_content(request.items):  # nothing readable: as the gateway assessor says, with no call
            return AssessorReply(status="failed",
                                 error=make_error("SECURITY_CONTENT_UNAVAILABLE", "판별할 내용이 없습니다.",
                                                  category=ErrorCategory.UNSUPPORTED))
        self.calls.append(request)
        return AssessorReply(status="output", output=marked_output(
            request, lambda item: self.marker in " ".join(str(value) for value in (item.content or {}).values())))


@dataclass
class FakeParserGateway:
    """Stands in for the gateway's layout route: `invoke(call, operation)` hands a fake adapter whose parser reads
    the source pages a request PDF holds (each page of a test PDF carries its number, `pdf_bytes`) from `pages`
    (page number → text), fails the pages in `failed` and leaves the pages in `unanswered` unconfirmed (as an
    adapter reports a page it cannot confirm read); an image request reads `figures` (the gray shade of the
    image, `with_image` → text). `requests` keeps the requests, `sent` what each one held (`("pdf", pages)` or
    `("png", shade)`)."""
    pages: dict[int, str] = field(default_factory=dict)
    failed: set[int] = field(default_factory=set)
    unanswered: set[int] = field(default_factory=set)
    figures: dict[int, str] = field(default_factory=dict)
    calls: list = field(default_factory=list)
    requests: list = field(default_factory=list)
    sent: list = field(default_factory=list)

    def decide(self, call):  # a parser is always registered and usable
        return None

    def sent_images(self) -> list:
        """The gray shade (or pixel) of each image sent alone."""
        return [held for kind, held in self.sent if kind == "png"]

    def operator_page_ocr(self):  # no operator default of how the whole-document parser reads
        return None

    def page_ocr_support(self, decision):  # the parser reads every page with forced OCR at 50-600 dpi (Upstage)
        return PageOcrSupport(forced_ocr=True, dpi_range=(50, 600))

    @staticmethod
    def held(request) -> tuple:
        """What a request holds, read while its file exists: `("pdf", source pages)` or `("png", gray shade)`."""
        if request.format == "pdf":
            return "pdf", tuple(int(page[NameObject("/TestSourcePage")]) for page in PdfReader(request.path).pages)
        with Image.open(request.path) as image:
            return "png", image.getpixel((0, 0))

    def _parse(self, request):
        self.requests.append(request)
        kind, held = self.held(request)
        self.sent.append((kind, held))
        box = [{"x": 0.1, "y": 0.1}, {"x": 0.9, "y": 0.1}, {"x": 0.9, "y": 0.2}, {"x": 0.1, "y": 0.2}]
        if kind == "png":
            text = self.figures.get(held, "")
            elements = [{"page": 1, "category": "paragraph", "content": {"text": text, "html": f"<p>{text}</p>"},
                         "coordinates": box}] if text else []
            return ParseResult("upstage", elements, {})
        elements = [{"page": index, "category": "paragraph", "content": {"text": self.pages[page],
                                                                          "html": f"<p>{self.pages[page]}</p>"},
                     "coordinates": box}
                    for index, page in enumerate(held, 1)
                    if page in self.pages and page not in self.failed | self.unanswered]
        failed = {index for index, page in enumerate(held, 1) if page in self.failed}
        unanswered = {index for index, page in enumerate(held, 1) if page in self.unanswered}
        return ParseResult("upstage", elements, {}, failed=failed, unavailable=unanswered)

    def invoke(self, call, operation):
        self.calls.append(call)

        def parse(request):  # as a parser does: cleared to go out first, then the request
            request.before_send()
            return self._parse(request)

        value = operation(SimpleNamespace(parser=lambda: SimpleNamespace(parse=parse)))
        usage = SimpleNamespace(to_contract=lambda: {"model": "fake-parser"})
        return SimpleNamespace(value=value, usage=usage)


@dataclass
class World:
    ingestion: Ingestion
    clock: FakeClock
    assessor: KeywordAssessor
    parser: FakeParserGateway
    models: ModelWorld | None = None  # set when the world runs the real gateway over a model registry
    # The fake-parser worlds test how pages are read by the whole-document parser, so their uploads ask for it unless a
    # test says otherwise (`whole_by_default = False`: the product default, the image parser reads only images).
    whole_by_default: bool = True

    @property
    def stores(self):
        return self.ingestion.runtime.stores

    def upload(self, data: bytes, name: str = "a.docx", actor: Actor = USER, **options):
        pages = name.lower().endswith((".pdf", ".png", ".jpg", ".jpeg"))  # only a page document has a page reading
        if self.models is None and self.whole_by_default and pages:  # what a test states is added to that choice
            options["page_ocr"] = {"whole_document": True, **dict(options.get("page_ocr") or {})}
        return self.ingestion.upload.register(UploadRequest(context=context(actor), file_name=name,
                                                            stream=io.BytesIO(data), collection_id="c1", **options))

    def run(self, *, without: tuple[JobKind, ...] = ()) -> int:
        """Run jobs until none is eligible; jobs of the `without` kinds stay queued. A worker that never gets
        idle (a job that is claimed again and again) fails here instead of repeating up to the worker's cap."""
        kinds = set(JobKind) - set(without) if without else None
        count = self.ingestion.worker(owner="worker-1", kinds=kinds).run_until_idle(max_jobs=MAX_JOBS)
        assert count < MAX_JOBS, f"the worker did not get idle within {MAX_JOBS} jobs"
        return count

    def jobs(self, document_id):
        return [(job.job.job_kind.value, job.status.value) for job in self.stores.jobs.list_for_document(document_id)]

    def phase(self, document_id):
        return self.stores.documents.get_processing_state(document_id).phase.value


def _world(stores, clock, settings=SETTINGS, models: ModelWorld | None = None) -> World:
    assessor, parser = KeywordAssessor(), FakeParserGateway()
    gateway = parser if models is None else ModelGateway(models.service, models.adapters,
                                                         store_document_policies(stores.documents))
    ingestion = assemble(stores, settings, BASE, assessor=assessor, gateway=gateway,
                         clock=clock.now)
    return World(ingestion, clock, assessor, parser, models)


def _memory_stores(request, objects_root, clock: FakeClock):
    """Memory stores whose dense index is the tests' Qdrant (`tests.support.qdrant`)."""
    client, prefix = qdrant_space(request)
    return memory_stores(objects_root, clock=clock.now, vectors=QdrantVectorIndex(client, prefix=prefix))


def memory_world(request) -> World:
    clock = FakeClock()
    return _world(_memory_stores(request, request.getfixturevalue("tmp_path") / "objects", clock), clock)


def postgres_world(request) -> World:
    clock = FakeClock()
    db = postgres_database(request)
    return _world(postgres_stores(db, request.getfixturevalue("tmp_path") / "objects", clock=clock.now), clock)


def registry_worlds(setup: Callable[[ModelWorld], None]):
    """(memory, postgres) world factories whose gateway is the real `ModelGateway` over a model registry that
    `setup` fills (mock HTTP transport: no provider is reached)."""
    def build(request, stores_of) -> World:
        clock, tmp_path = FakeClock(), request.getfixturevalue("tmp_path")
        models = make_world(tmp_path)
        setup(models)
        return _world(stores_of(request, tmp_path / "objects", clock), clock, models=models)

    def memory(request) -> World:
        return build(request, _memory_stores)

    def postgres(request) -> World:
        return build(request, lambda request, root, clock: postgres_stores(postgres_database(request), root,
                                                                           clock=clock.now))
    return memory, postgres


# --- synthetic fixtures -------------------------------------------------------------------------------------


def use_mode(stores, mode: str) -> None:
    """The security assessment mode in force (contract 3.13 #51), put in the store directly, before any upload."""
    from datetime import UTC, datetime

    from indexer.contract.ingestion import SecurityAssessmentSettings

    saved = stores.security.get_settings()
    if saved is None or saved.mode != mode:
        stores.security.put_settings(SecurityAssessmentSettings(
            base_instructions_version=BASE.version, additional_instructions=None,
            additional_instructions_version=None, updated_by=ADMIN.to_contract(),
            updated_at=datetime(2026, 1, 1, tzinfo=UTC), mode=mode))


def docx_bytes(*paragraphs: str, table: list[list[str]] | None = None) -> bytes:
    document = DocxDocument()
    document.add_heading("제목", level=1)
    for text in paragraphs:
        document.add_paragraph(text)
    if table:
        grid = document.add_table(rows=len(table), cols=len(table[0]))
        for row_index, row in enumerate(table):
            for column, value in enumerate(row):
                grid.cell(row_index, column).text = value
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def pdf_bytes(*pages: str) -> bytes:
    """A PDF whose pages carry the given text layer (an empty string makes an empty page) and their number."""
    writer = PdfWriter()
    for number, text in enumerate(pages, 1):
        page = writer.add_blank_page(612, 792)
        page[NameObject("/TestSourcePage")] = NumberObject(number)  # read back by `FakeParserGateway`
        if not text:
            continue
        font = writer._add_object(DictionaryObject({
            NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica")}))
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject(
            {NameObject("/F1"): font})})
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 72 400 Td ({text}) Tj ET".encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _append_drawing(data: bytes, page_number: int, operators: bytes, xobjects: dict | None = None) -> bytes:
    """`data` with `operators` drawn after the content of `page_number` (1-based), `xobjects` added to its
    resources (name → stream builder taking the writer)."""
    reader = PdfReader(io.BytesIO(data))
    writer = PdfWriter(clone_from=reader)
    page = writer.pages[page_number - 1]
    if NameObject("/Resources") not in page:
        page[NameObject("/Resources")] = DictionaryObject()
    resources = page[NameObject("/Resources")].get_object()
    if xobjects:
        found = resources.get(NameObject("/XObject"))
        objects = found.get_object() if found is not None else DictionaryObject()
        for name, build in xobjects.items():
            objects[NameObject(name)] = build(writer)
        resources[NameObject("/XObject")] = objects
    contents = page.get_contents()
    stream = DecodedStreamObject()
    stream.set_data((contents.get_data() if contents is not None else b"") + b"\n" + operators)
    page[NameObject("/Contents")] = writer._add_object(stream)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _image(width: int, height: int, shade: int):
    def build(writer):
        image = DecodedStreamObject()
        image.set_data(bytes([shade]) * (width * height))
        image.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Image"),
                      NameObject("/Width"): NumberObject(width), NameObject("/Height"): NumberObject(height),
                      NameObject("/ColorSpace"): NameObject("/DeviceGray"),
                      NameObject("/BitsPerComponent"): NumberObject(8)})
        return writer._add_object(image)
    return build


def with_image(data: bytes, page_number: int, *, name: str = "/Im1", size: int = 32, shade: int = 128,
               box: tuple[float, float, float, float] = (72, 500, 200, 100)) -> bytes:
    """`data` with a gray `size`×`size` image drawn on `page_number` at `box` (x, y, width, height in points); the
    same `shade` gives the same image content."""
    x, y, width, height = box
    return _append_drawing(data, page_number, f"q {width} 0 0 {height} {x} {y} cm {name} Do Q".encode(),
                           {name: _image(size, size, shade)})

