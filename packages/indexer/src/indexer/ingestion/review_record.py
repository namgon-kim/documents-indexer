"""What is kept beside a generation for review (3.16): the original reading, every usable answer given about it and
the generation's items with their states. A later review applies the answers to the same reading again, so nothing is
parsed again and the same question is not asked of the same model twice."""
import json
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any

from indexer.contract.review import (
    ItemState,
    Override,
    RefinementStageState,
    ReviewStage,
    StageState,
    TypoSuggestion,
    UnresolvedItem,
)
from indexer.ingestion.parser_output import ParserOutput, output_from_json, output_to_json
from indexer.ingestion.refinement import Answer


def _versions(objects, document_id: str, generation: int) -> list[str]:
    return objects.list_keys(f"documents/{document_id}/review/{generation}")


def next_key(objects, document_id: str, generation: int) -> str:
    """Objects are never rewritten: every change of a generation's record is a new version, the last one in force.
    One writer at a time: the job that holds the document, or a request under the document's lock."""
    return f"documents/{document_id}/review/{generation}/{len(_versions(objects, document_id, generation)):06d}.json"


@dataclass
class ReviewRecord:
    output: ParserOutput
    items: list[UnresolvedItem]
    answers: list[Answer] = field(default_factory=list)
    stages: list[ReviewStage] = field(default_factory=list)  # the stages that have run
    # how the reading was made (`extract`): what the parser could not use, and who read what (2.4)
    missing: dict[str, str] = field(default_factory=dict)
    provenance: dict[str, Any] | None = None
    suggestions: list[TypoSuggestion] = field(default_factory=list)
    # the person's choices as they stand in this generation (`Choices` is what is in force)
    overrides: list[Override] = field(default_factory=list)
    asked_texts: list[str] = field(default_factory=list)  # requests for suggestions already answered (`typo_key`)
    applied: list[list[Any]] = field(default_factory=list)  # the answers this generation holds: [item, verdict, value]

    def stream(self) -> BytesIO:
        return BytesIO(json.dumps({
            "reading": output_to_json(self.output), "items": [item.to_contract() for item in self.items],
            "answers": [answer.to_json() for answer in self.answers],
            "stages": [stage.value for stage in self.stages], "missing": self.missing,
            "provenance": self.provenance, "suggestions": [item.to_contract() for item in self.suggestions],
            "overrides": [item.to_contract() for item in self.overrides], "asked_texts": self.asked_texts,
            "applied": self.applied}, ensure_ascii=False).encode())


def load(objects, document_id: str, generation: int) -> ReviewRecord | None:
    versions = _versions(objects, document_id, generation)
    if not versions:
        return None
    with objects.get(versions[-1]) as stream:
        data: dict[str, Any] = json.loads(stream.read())
    return ReviewRecord(output_from_json(data["reading"]),
                        [UnresolvedItem.model_validate(item) for item in data["items"]],
                        [Answer.from_json(answer) for answer in data["answers"]],
                        [ReviewStage(stage) for stage in data["stages"]], data["missing"], data["provenance"],
                        [TypoSuggestion.model_validate(item) for item in data["suggestions"]],
                        [Override.model_validate(item) for item in data["overrides"]], data["asked_texts"],
                        data["applied"])


def stage_states(record: ReviewRecord) -> list[RefinementStageState]:
    states = []
    for stage in ReviewStage:
        items = [item for item in record.items if item.stage == stage]
        counts = {state: sum(item.state == state for item in items) for state in ItemState}
        if stage == ReviewStage.B and record.output.whole_document_parser:
            state = StageState.NOT_APPLICABLE
        elif not items:
            state = StageState.NONE
        elif stage not in record.stages or counts[ItemState.OPEN] == len(items):
            state = StageState.NOT_RUN
        elif counts[ItemState.FAILED] == len(items):
            state = StageState.FAILED
        elif counts[ItemState.FAILED] or counts[ItemState.OPEN]:
            state = StageState.PARTIAL
        else:
            state = StageState.COMPLETED
        states.append(RefinementStageState(stage=stage, state=state, item_counts=counts))
    return states


@dataclass
class Choices:
    """What the person chose about a document's suggestions (3.16, 3.11). Kept per document, apart from any
    generation: a generation that fails, is held or is replaced takes no choice with it. Every build applies them.
    Written only by a request, under the document's lock."""
    overrides: list[Override] = field(default_factory=list)
    decided: dict[str, str] = field(default_factory=dict)  # suggestion id → accepted | rejected


def load_choices(objects, document_id: str) -> Choices:
    versions = objects.list_keys(f"documents/{document_id}/choices")
    if not versions:
        return Choices()
    with objects.get(versions[-1]) as stream:
        data = json.loads(stream.read())
    return Choices([Override.model_validate(item) for item in data["overrides"]], data["decided"])


def save_choices(objects, document_id: str, choices: Choices) -> None:
    number = len(objects.list_keys(f"documents/{document_id}/choices"))
    objects.put(f"documents/{document_id}/choices/{number:06d}.json", BytesIO(json.dumps(
        {"overrides": [item.to_contract() for item in choices.overrides], "decided": choices.decided},
        ensure_ascii=False).encode()))
