"""The documents the cases name, as the metadata stored at ingestion describes them (issue #56 follow-up).

Upload decides what a file is — its format and its source units (`inspect`: pages, sheets, slides, sections, or one
whole file) — and the extraction stores that list with each generation. The evaluation reads it; it never opens a
file again. A case is written by a person in the terms of the file (a page, a sheet, a row), and this module turns
each evidence into the source unit it means:

- a document that is one whole file (CSV, TSV, TXT, Markdown, DOCX) has no place to name: an evidence names none,
  and a place named for it (a page, a sheet) is refused — there is none;
- any other document needs the place named, and the place must exist: a page or slide number within the document's
  units, a section number, a sheet by its name (compared as the same text: normalization and case do not matter);
- `a1_range` narrows a sheet, or a whole-file table (a CSV's rows and columns); `paragraph` narrows an HWP section
  (an HWPX section has no paragraph positions to judge by).

What is resolved is the unit's own id, which every location of a hit carries (`SourceLocation.source_unit_id`), so a
hit is placed by the same fact the case was resolved by, whatever the format (`location`).

The metadata read is that of the generation the snapshot pins, of the documents the requester can read. A document
the requester cannot read, or that does not exist, is not described (that would tell whether it exists): its
evidence stays unresolved and never matches; the cases holding such evidence are reported (`Resolution.unresolved`).
Anything else that does not fit is a mistake of the case and stops the evaluation before a search is made, all
mistakes listed at once (`CaseProblems`).
"""
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, replace

from indexer.evaluation.cases import Case, CaseError, Evidence
from indexer.evaluation.session import EvaluationSession

WHOLE_FILE = "whole_file"
PAGE, SHEET, SLIDE, SECTION = "page", "sheet", "slide", "section"


@dataclass(frozen=True)
class UnitInfo:
    kind: str
    ordinal: int
    label: str | None
    unit_id: str


@dataclass(frozen=True)
class DocumentInfo:
    format: str
    units: tuple[UnitInfo, ...]


class UnresolvableEvidence(ValueError):
    """The evidence names a place the document does not have (the message never carries content)."""


class CaseProblems(CaseError):
    """Cases that do not fit their documents, one line each."""

    def __init__(self, problems: Sequence[str]):
        super().__init__("cases that do not fit their documents:\n" + "\n".join(f"  {item}" for item in problems))
        self.problems = list(problems)


@dataclass(frozen=True)
class Resolution:
    cases: list[Case]
    unresolved: list[str]  # ids of cases with evidence on documents the requester cannot read, or that are not there


def _same(left: str, right: str) -> bool:
    return unicodedata.normalize("NFC", left).strip().casefold() == unicodedata.normalize("NFC", right).strip().casefold()


def _range(units: Sequence[UnitInfo], noun: str) -> str:
    ordinals = sorted(unit.ordinal for unit in units)
    return f"the document has {len(ordinals)} {noun}s ({ordinals[0]}-{ordinals[-1]})" if ordinals else \
        f"the document has no {noun}s"


def resolve_evidence(evidence: Evidence, info: DocumentInfo) -> Evidence:
    """The evidence with the id of the source unit it means, or `UnresolvableEvidence` with why not."""
    units = info.units
    if not units:
        raise UnresolvableEvidence("the document has no source units recorded: it needs to be processed again")
    named = [name for name in (PAGE, SHEET, SLIDE, SECTION) if getattr(evidence, name) is not None]
    if len(units) == 1 and units[0].kind == WHOLE_FILE:
        if named or evidence.paragraph is not None:
            raise UnresolvableEvidence(f"the document is one whole file: it has no {named[0] if named else 'section'} "
                                       "to name; give the row, column or a1_range inside it instead")
        return replace(evidence, unit_id=units[0].unit_id)
    if not named:
        kinds = sorted({unit.kind for unit in units})
        raise UnresolvableEvidence(f"the document has {len(units)} units ({', '.join(kinds)}): name which one "
                                   "(page, sheet, slide or section)")
    kind = named[0]
    of_kind = [unit for unit in units if unit.kind == kind]
    if kind == SHEET:
        found = [unit for unit in of_kind if unit.label is not None and _same(unit.label, evidence.sheet)]
        if not found:
            names = ", ".join(sorted(unit.label for unit in of_kind if unit.label)) or "none"
            raise UnresolvableEvidence(f"the document has no sheet of that name (its sheets: {names})")
        if len(found) > 1:
            raise UnresolvableEvidence("the sheet name matches more than one sheet")
        unit = found[0]
    else:
        wanted = getattr(evidence, kind)
        unit = next((item for item in of_kind if item.ordinal == wanted), None)
        if unit is None:
            raise UnresolvableEvidence(f"{kind} {wanted} does not exist: {_range(of_kind, kind)}")
    if evidence.a1_range is not None and kind != SHEET:
        raise UnresolvableEvidence("an a1_range goes with a sheet (or a whole-file table), not with a "
                                   f"{kind}")
    if evidence.paragraph is not None and info.format != "hwp":
        raise UnresolvableEvidence("a paragraph can only be named in an HWP section (an HWPX section has no "
                                   "paragraph positions)")
    return replace(evidence, unit_id=unit.unit_id)


class DocumentCatalog:
    """What is stored about the documents of a session's snapshot, read when asked for."""

    def __init__(self, session: EvaluationSession):
        self.session = session
        self._cache: dict[str, DocumentInfo | None] = {}

    def info(self, document_id: str) -> DocumentInfo | None:
        """None: the requester cannot read the document in this snapshot, or it is not published there."""
        if document_id not in self._cache:
            self._cache[document_id] = self._read(document_id)
        return self._cache[document_id]

    def _read(self, document_id: str) -> DocumentInfo | None:
        session = self.session
        generation = session.generations.get(document_id)
        if generation is None or document_id not in session.readable:
            return None
        record = session.agent.deps.documents.get_document(document_id)
        if record is None:
            return None
        units = session.agent.deps.models.list_source_units(document_id, generation)
        return DocumentInfo(str(getattr(record.document.format, "value", record.document.format)),
                            tuple(UnitInfo(unit.unit_kind.value, unit.ordinal, unit.label, unit.source_unit_id)
                                  for unit in sorted(units, key=lambda unit: (unit.unit_kind.value, unit.ordinal))))


def resolve_cases(session: EvaluationSession, cases: Sequence[Case]) -> Resolution:
    """Every evidence of every case resolved against its document's stored metadata (module doc)."""
    catalog = DocumentCatalog(session)
    problems: list[str] = []
    unresolved: list[str] = []
    resolved: list[Case] = []
    for case in cases:
        evidence = []
        for index, item in enumerate(case.evidence, 1):
            info = catalog.info(item.document_id)
            if info is None:
                if case.case_id not in unresolved:
                    unresolved.append(case.case_id)
                evidence.append(item)
                continue
            try:
                evidence.append(resolve_evidence(item, info))
            except UnresolvableEvidence as error:
                problems.append(f"case {case.case_id}, evidence {index}: {error}")
                evidence.append(item)
        resolved.append(replace(case, evidence=tuple(evidence)))
    if problems:
        raise CaseProblems(problems)
    return Resolution(resolved, unresolved)
