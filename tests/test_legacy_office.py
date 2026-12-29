"""Legacy Office originals (DOC, XLS, PPT; contract 3.6 `format_conversion`, issue #78).

The committed samples are real compound files written by LibreOffice from documents made with python-docx, openpyxl
and python-pptx. The ingestion tests stand a converter in for the service (it answers the OOXML the test names), so
they check this side: what is stored, what is read from what, and what a failure leaves. The service itself is
tested with a stand-in `soffice`, and the last tests run the samples through a real converter when
`INDEXER_CONVERTER_URL` names one.
"""
import io
import os
import stat
import sys
import threading
from dataclasses import replace
from pathlib import Path

import olefile
import pytest
from indexer.contract.documents import READ_AS, DocumentFormat, reading_format
from indexer.contract.jobs import JobKind, JobStatus
from indexer.contract.values import CoverageGapReason, ElementPurpose
from indexer.converter import server
from indexer.ingestion.conversion import content_identity, readable_object
from indexer.ingestion.errors import IngestionError
from indexer.ingestion.formats import PROCESSABLE, detect_format
from indexer.ingestion.model_build import build_model
from indexer.parsing import office_converter

from tests import test_native_image_reading as native
from tests.support.contract_suite import implementations
from tests.support.ingestion import USER, context, memory_world, postgres_world
from tests.test_model_build import OPTIONS, pdf
from tests.test_native_image_reading import INVOICE, _docx, _pptx, _xlsx

world = implementations(memory=memory_world, postgres=postgres_world)
external_parser = native.external_parser
SAMPLES = Path(__file__).parent / "fixtures" / "legacy_office"
KINDS = ("doc", "xls", "ppt")
OOXML = {"doc": _docx, "xls": _xlsx, "ppt": _pptx}


def _sample(kind: str) -> bytes:
    return (SAMPLES / f"sample.{kind}").read_bytes()


class FakeConverter:
    def __init__(self, *shades: int):
        self.shades, self.calls, self.error = shades, [], None

    def __call__(self, data: bytes, source: str, target: str) -> bytes:
        self.calls.append((source, target))
        assert data == _sample(source)  # the original is what is converted
        if self.error:
            raise office_converter.ConversionError(self.error)
        return OOXML[source](*self.shades)


def _with_converter(w, *shades: int) -> FakeConverter:
    w.ingestion.runtime.converter = FakeConverter(*shades)
    return w.ingestion.runtime.converter


def _elements(w, document_id):
    generation = w.stores.publication.generation_state(document_id).active_generation
    return w.stores.models.list_elements(document_id, generation, limit=1000).items


def _document(w, document_id):
    return w.stores.documents.get_document(document_id).document


def test_every_legacy_format_is_processable_and_read_as_its_successor():
    assert {kind.value: READ_AS[kind].value for kind in READ_AS} == {"doc": "docx", "xls": "xlsx", "ppt": "pptx"}
    assert set(READ_AS) <= PROCESSABLE and set(READ_AS.values()) <= PROCESSABLE
    assert all(reading_format(item) == item for item in DocumentFormat if item not in READ_AS)


@pytest.mark.parametrize("kind", KINDS)
def test_a_legacy_original_is_converted_once_and_read_as_its_successor(world, kind):
    converter = _with_converter(world, INVOICE)
    world.parser.figures = {INVOICE: "invoice total"}
    data = _sample(kind)
    document_id = world.upload(data, name=f"a.{kind}").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    assert converter.calls == [(kind, f"{kind}x")]
    document = _document(world, document_id)
    # the original stays the document: format, hash and stored bytes; the converted file is a derived object of it
    assert document.format.value == kind and document.file.size_bytes == len(data)
    with world.stores.objects.get(document.file.object_key) as stream:
        assert stream.read() == data
    assert readable_object(document) in world.stores.objects.list_keys(f"documents/{document_id}")
    assert readable_object(document) != document.file.object_key
    elements = _elements(world, document_id)
    assert all(element.provenance.converted for element in elements)
    assert {element.provenance.route.value for element in elements if element.provenance.origin.value == "source"
            } == {"format_conversion"}
    assert world.parser.sent == [("png", INVOICE)]  # the picture alone, never the document
    assert "invoice total" in {element.text for element in elements}
    units = world.stores.models.list_source_units(document_id, 1)
    assert {unit.source_layer.value for unit in units} == {"converted"}


@pytest.mark.parametrize("kind", KINDS)
def test_a_document_that_denies_external_transfer_keeps_the_picture_unread_and_says_so(external_parser, kind):
    w = external_parser
    _with_converter(w, INVOICE)  # the converter is part of the system: converting is not an external transfer
    document_id = w.upload(_sample(kind), name=f"a.{kind}", document_external_transfer="denied").document_id
    w.run()
    assert w.phase(document_id) == "basic_published"
    assert w.models.http.requests == []
    state = w.stores.documents.get_processing_state(document_id)
    assert "parser_unavailable_text_and_tables_only" in state.quality_warnings
    units = w.stores.models.list_source_units(document_id, 1)
    assert CoverageGapReason.DEFERRED in {reason for unit in units for coverage in unit.evidence_coverage
                                         for reason in coverage.extracted.reasons}


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("error, reason, code", [("failed", "corrupted", "INVALID_DOCUMENT"),
                                                  ("timeout", "extraction_limit_exceeded", "CONVERSION_TIMEOUT")])
def test_a_conversion_that_fails_fails_that_document_with_its_reason_and_a_retry_reads_it(world, kind, error,
                                                                                         reason, code):
    converter = _with_converter(world)
    converter.error = error
    failed = world.upload(_sample(kind), name=f"a.{kind}").document_id
    other = world.upload(_docx(), name="b.docx").document_id
    world.run()
    state = world.stores.documents.get_processing_state(failed)
    assert (world.phase(failed), state.failure.reason.value, state.failure.error.code) == ("failed", reason, code)
    assert world.phase(other) == "basic_published"
    converter.error = None
    world.ingestion.control.retry(context(USER), failed)
    world.run()
    assert world.phase(failed) == "basic_published"


def test_a_converter_that_cannot_be_reached_is_tried_again_and_then_fails_the_document(world):
    converter = _with_converter(world)
    converter.error = "unavailable"
    document_id = world.upload(_sample("doc"), name="a.doc").document_id
    world.run()
    assert world.jobs(document_id) == [("inspect", JobStatus.RETRY_WAIT.value)]
    for _ in range(3):
        world.clock.advance(minutes=5)
        world.run()
    state = world.stores.documents.get_processing_state(document_id)
    assert (state.failure.reason.value, state.failure.error.code) == ("provider_unavailable", "CONVERTER_UNAVAILABLE")


def test_deleting_the_document_removes_the_converted_file(world):
    _with_converter(world)
    document_id = world.upload(_sample("doc"), name="a.doc").document_id
    world.run()
    world.ingestion.control.cancel(context(USER), document_id)
    world.run()
    assert world.stores.objects.list_keys(f"documents/{document_id}") == []
    assert any(job.job.job_kind == JobKind.DELETE_DOCUMENT for job in world.stores.jobs.list_for_document(document_id))


def test_another_converter_revision_is_another_derived_file_and_another_reading(world, monkeypatch):
    _with_converter(world)
    document_id = world.upload(_sample("doc"), name="a.doc").document_id
    document = _document(world, document_id)
    before = (content_identity(document), readable_object(document))
    monkeypatch.setattr("indexer.ingestion.conversion.CONVERSION_REVISION", office_converter.CONVERSION_REVISION + 1)
    assert content_identity(document) != before[0] and readable_object(document) != before[1]
    assert content_identity(document).startswith(document.file.sha256)


# --- the upload looks into the compound file ----------------------------------------------------------------------


def _detect(tmp_path, data: bytes, name: str):
    path = tmp_path / "body"
    path.write_bytes(data)
    return detect_format(path, name)


@pytest.mark.parametrize("name", KINDS)
@pytest.mark.parametrize("content", KINDS)
def test_the_streams_must_be_those_of_the_format_the_name_says(tmp_path, content, name):
    if content == name:
        assert _detect(tmp_path, _sample(content), f"a.{name}").format.value == name
        return
    with pytest.raises(IngestionError) as refused:
        _detect(tmp_path, _sample(content), f"a.{name}")
    assert refused.value.code == "INVALID_FORMAT"


def _rewritten(tmp_path, kind: str, stream: str, change) -> bytes:
    path = tmp_path / f"changed.{kind}"
    path.write_bytes(_sample(kind))
    with olefile.OleFileIO(str(path), write_mode=True) as document:
        data = bytearray(document.openstream(stream).read())
        change(data)
        document.write_stream(stream, bytes(data))
    return path.read_bytes()


def _set(offset: int, value: bytes):
    def change(data: bytearray):
        data[offset:offset + len(value)] = value
    return change


def _after_bof(data: bytearray):  # the record after BOF becomes `FilePass` (0x002F)
    at = 4 + int.from_bytes(data[2:4], "little")
    data[at:at + 2] = (0x002F).to_bytes(2, "little")


@pytest.mark.parametrize("kind, stream, change", [
    ("doc", "WordDocument", lambda data: data.__setitem__(11, data[11] | 0x01)),
    ("xls", "Workbook", _after_bof),
    ("ppt", "Current User", _set(12, (0xF3D1C4DF).to_bytes(4, "little"))),
])
def test_an_encrypted_legacy_file_is_refused_at_upload(tmp_path, kind, stream, change):
    with pytest.raises(IngestionError) as refused:
        _detect(tmp_path, _rewritten(tmp_path, kind, stream, change), f"a.{kind}")
    assert refused.value.code == "ENCRYPTED_FILE"


@pytest.mark.parametrize("kind", KINDS)
def test_a_damaged_compound_file_is_refused_or_taken_and_never_breaks_the_upload(tmp_path, kind):
    data = _sample(kind)
    cuts = [8, 9, 511, 512, 513, 1024, *range(1500, len(data), max(len(data) // 23, 1))]
    damaged = [data[:cut] for cut in cuts]
    damaged += [data[:cut] + b"\xff" * 64 + data[cut + 64:] for cut in cuts if cut + 64 < len(data)]
    for body in damaged:
        try:
            assert _detect(tmp_path, body, f"a.{kind}").format.value == kind
        except IngestionError as refused:
            assert refused.code in ("INVALID_FORMAT", "ENCRYPTED_FILE")


# --- the service, with a stand-in soffice -------------------------------------------------------------------------

_SOFFICE = """#!{python}
import pathlib, sys, time
args = sys.argv[1:]
profile = pathlib.Path(args[0].split("=", 1)[1].removeprefix("file://"))
assert "DisableMacrosExecution" in (profile / "user" / "registrymodifications.xcu").read_text()
out, source = pathlib.Path(args[args.index("--outdir") + 1]), pathlib.Path(args[-1])
mode = source.read_bytes()
if mode == b"sleep":
    time.sleep(30)
if mode == b"crash":
    sys.exit(139)
if mode != b"nothing":
    target = args[args.index("--convert-to") + 1].split(":")[0]
    (out / f"source.{{target}}").write_bytes(b"made from " + mode)
"""


@pytest.fixture
def service(tmp_path, monkeypatch):
    soffice = tmp_path / "soffice"
    soffice.write_text(_SOFFICE.format(python=sys.executable))
    soffice.chmod(soffice.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(server, "SOFFICE", str(soffice))
    monkeypatch.setattr(server, "TIMEOUT_SECONDS", 3.0)
    socket_path = Path("/tmp") / f"converter-{os.getpid()}.sock"  # a Unix socket path has a short limit
    running = server.serve(f"unix://{socket_path}")
    threading.Thread(target=running.serve_forever, daemon=True).start()
    monkeypatch.setenv(office_converter.URL_ENV, f"unix://{socket_path}")
    yield running
    running.shutdown()
    running.server_close()
    socket_path.unlink(missing_ok=True)


@pytest.mark.parametrize("source, target", sorted(server.CONVERSIONS))
def test_the_service_converts_every_pair_it_offers_over_its_socket(service, source, target):
    assert office_converter.convert(b"original", source, target) == b"made from original"


@pytest.mark.parametrize("body, reason", [(b"nothing", "failed"), (b"sleep", "timeout"), (b"crash", "unavailable")])
def test_the_service_says_why_there_is_no_result(service, body, reason):
    with pytest.raises(office_converter.ConversionError) as raised:
        office_converter.convert(body, "doc", "docx")
    assert raised.value.reason == reason


def test_the_development_relay_passes_a_conversion_on_to_the_socket(service, monkeypatch):
    relay = server.forward("http://127.0.0.1:0", service.server_address)
    threading.Thread(target=relay.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv(office_converter.URL_ENV, f"http://127.0.0.1:{relay.server_address[1]}")
        assert office_converter.convert(b"original" * 500_000, "doc", "docx") == b"made from " + b"original" * 500_000
    finally:
        relay.shutdown()
        relay.server_close()


def test_without_a_converter_nothing_is_converted_in_this_process(monkeypatch):
    monkeypatch.delenv(office_converter.URL_ENV, raising=False)
    with pytest.raises(office_converter.ConversionError) as raised:
        office_converter.convert(b"x", "doc", "docx")
    assert raised.value.reason == "unavailable"


# --- with a real converter ------------------------------------------------------------------------------------------

real = pytest.mark.skipif(not os.getenv(office_converter.URL_ENV), reason="INDEXER_CONVERTER_URL is not set")


@real
@pytest.mark.parametrize("kind, said", [("doc", ["legacy 본문 문단", "볼트 | 3"]), ("xls", ["볼트 | 3", "숨김 시트 값"]),
                                        ("ppt", ["첫 슬라이드", "숨긴 슬라이드", "셋째 슬라이드"])])
def test_a_real_conversion_keeps_text_tables_pictures_and_places(world, kind, said):
    world.parser.figures = {INVOICE: "invoice total"}
    document_id = world.upload(_sample(kind), name=f"a.{kind}").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    elements = _elements(world, document_id)
    text = "\n".join(element.text or "" for element in elements)
    assert all(item in text for item in [*said, "invoice total"])
    assert world.parser.sent == [("png", INVOICE)]
    places = {(element.source_locations[0].sheet_name, element.source_locations[0].slide_number)
              for element in elements}
    expected = {"doc": {(None, None)}, "xls": {("Stock", None), ("Hidden", None)},
                "ppt": {(None, 1), (None, 2), (None, 3)}}[kind]
    assert expected <= places


@real
@pytest.mark.parametrize("kind", KINDS)
def test_a_real_converter_makes_nothing_of_a_file_that_is_not_one(kind):
    with pytest.raises(office_converter.ConversionError) as raised:
        office_converter.convert(_sample(kind)[:1024] + b"broken", kind, f"{kind}x")
    assert raised.value.reason == "failed"


# --- charts are recorded as not converted, with no renderer ----------------------------------------------------------


def _chart_workbook(title, large: bool = False) -> bytes:
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference

    book, out = Workbook(), io.BytesIO()
    sheet = book.active
    sheet.title = "Data"
    sheet.append(("name", "amount"))
    for row in range(1, 3):
        sheet.append((f"n{row}", row))
    chart = BarChart()
    chart.title = title
    chart.add_data(Reference(sheet, min_col=2, min_row=1, max_row=3))
    sheet.add_chart(chart, "D2")
    book.save(out)
    return out.getvalue()


@pytest.mark.parametrize("title", ["월별 매출", None])
@pytest.mark.parametrize("large", [False, True])
def test_a_chart_is_kept_as_not_converted_and_the_document_says_so(world, monkeypatch, title, large):
    monkeypatch.delenv(office_converter.URL_ENV, raising=False)  # no converter has a part in this
    if large:  # the sheet is read as a stream, as one beyond the direct-extraction limits is
        monkeypatch.setattr("indexer.ingestion.routes.local.streamed_sheets", lambda book: list(book.sheets))
    document_id = world.upload(_chart_workbook(title), name="c.xlsx").document_id
    world.run()
    assert world.phase(document_id) == "basic_published"
    [chart] = [element for element in _elements(world, document_id) if "미변환" in (element.text or "")]
    assert chart.text == "[미변환 막대형 차트] (Data!D2)" and chart.purpose == ElementPurpose.NOTICE
    said = [element for element in _elements(world, document_id) if element.text == "월별 매출"]
    assert [element.purpose.value for element in said] == (["content"] if title else [])  # the source's own title, apart
    assert chart.source_locations[0].sheet_name == "Data"
    warnings = world.stores.documents.get_processing_state(document_id).quality_warnings
    assert "차트 1개는 변환하지 않았습니다. 차트의 값과 모양은 읽지 않았습니다." in warnings


def test_what_is_inferred_from_a_converted_file_says_it_is_converted_too():
    build = build_model(replace(pdf(), converted=True), OPTIONS)
    assert build.relations and all(relation.provenance.converted for relation in build.relations)
