"""`lookup_entity` (6.6) and `get_relations` (6.7).

The model build stores L0 structural relations per generation (`caption_of`, `continues`, ...). No entity index
(L1) is built yet (plan P-16), so `lookup_entity` is `unsupported` (`CAPABILITY_UNAVAILABLE`) for every input
and the `entity` layer of `get_relations` holds nothing: asking only for it is unsupported, and the structural
layer answers on its own. Nothing pretends to a complete entity scan.

Relations are returned only when every endpoint document passes `can_access` (4.9 관계·개체); a relation that
fails is left out with no trace of its endpoint. Semantic relations come with `usable_as_evidence = false` and
never become evidence (6.7).
"""
from indexer.contract.base import canonical_hash
from indexer.contract.enums import CheckType, RelationLayer, RelationType
from indexer.contract.model import Relation, RelationEndpoint
from indexer.contract.tools import GetRelationsInput, LookupEntityInput, ToolOutcome
from indexer.contract.values import Continuation
from indexer.store.base import decode_cursor, encode_cursor
from indexer.store.errors import StoreError
from indexer.store.model.interface import ModelStore
from indexer.store.publication.interface import PublicationStore
from indexer.tools.common import (
    Facts,
    Item,
    RunScope,
    ToolRun,
    accessible,
    fail,
    make_evidence,
    performed,
    unsupported,
)

RELATIONS = "tool.get_relations"
PAGE = 50
# Layers with stored data in this build (contract 2.9 L0); entity (L1) and semantic (L3) data are not built yet.
STORED_LAYERS = frozenset({RelationLayer.STRUCTURAL})


def run_lookup_entity(request: LookupEntityInput) -> ToolRun:
    raise unsupported("no entity index is built for the snapshot's documents")


def _endpoint_documents(endpoint: RelationEndpoint, relation: Relation) -> set[str]:
    if endpoint.element_ref is not None:
        return {endpoint.element_ref.document_id}
    if endpoint.document_id is not None:
        return {endpoint.document_id}
    return {relation.document_id}


def _matches(endpoint: RelationEndpoint, start: RelationEndpoint) -> bool:
    if start.element_ref is not None and endpoint.element_ref is not None:
        a, b = start.element_ref, endpoint.element_ref
        return (a.document_id, a.generation, a.element_id) == (b.document_id, b.generation, b.element_id)
    return start.document_id is not None and endpoint.document_id == start.document_id


def run_get_relations(models: ModelStore, publication: PublicationStore, facts: Facts, scope: RunScope,
                      request: GetRelationsInput) -> ToolRun:
    start = request.from_
    layers = set(request.layers or (RelationLayer.STRUCTURAL, RelationLayer.ENTITY))
    if start.entity_id is not None or not layers & STORED_LAYERS:
        raise unsupported("only structural relations of elements and documents are stored")
    document_id = start.element_ref.document_id if start.element_ref else start.document_id
    generation = publication.visible_generation(scope.snapshot_id, document_id)
    if generation is None or (start.element_ref is not None and start.element_ref.generation != generation):
        raise fail("EVIDENCE_NOT_FOUND", "근거를 찾을 수 없습니다.")
    types = set(request.relation_types or ())
    found = []
    for relation in models.list_relations(document_id, generation):
        if relation.layer not in layers or (types and relation.relation_type not in types):
            continue
        if relation.relation_type == RelationType.SEMANTIC:
            continue  # no semantic layer is requested by default; stored semantic data is not built (6.7)
        outgoing = _matches(relation.source, start)
        incoming = _matches(relation.target, start)
        if not ((outgoing and request.direction in ("outgoing", "both"))
                or (incoming and request.direction in ("incoming", "both"))):
            continue
        documents = _endpoint_documents(relation.source, relation) | _endpoint_documents(relation.target, relation)
        if not accessible(scope.request_context, facts, documents | {relation.document_id}):
            continue
        found.append((relation, "outgoing" if outgoing else "incoming"))
    found.sort(key=lambda item: item[0].relation_id)
    binding = canonical_hash({"operation": RELATIONS, "snapshot": scope.snapshot_id,
                              "input": request.model_dump(mode="json", by_alias=True, exclude={"cursor"})})
    try:
        offset = int(decode_cursor(request.cursor, binding) or 0)
    except StoreError as error:
        raise fail("CURSOR_INVALID", "cursor was issued for other conditions") from error
    page = found[offset:offset + PAGE]
    has_more = offset + len(page) < len(found)
    continuation = Continuation(has_more=has_more,
                                next_cursor=encode_cursor(str(offset + len(page)), binding) if has_more else None)
    target = [start.element_ref.model_copy(update={"range": None})] if start.element_ref else []
    done = performed(CheckType.RELATION_LOOKUP, conditions=[request.model_dump_json(by_alias=True,
                                                                                    exclude={"cursor"})],
                     target=target, completed=target, continuation=continuation, exhaustive=not has_more)
    items = relation_items(scope, page)
    output = {"items": [relation.to_contract() for relation, _ in page], "continuation": continuation.to_contract(),
              "total_count": None}
    if not found:
        return ToolRun(ToolOutcome.EMPTY, done, output, [])
    return ToolRun(ToolOutcome.OK, done, output, items)


def relation_items(scope: RunScope, page: list[tuple[Relation, str]]) -> list[Item]:
    items = []
    for relation, direction in page:
        other = relation.target if direction == "outgoing" else relation.source
        content = {"relation_type": relation.relation_type.value, "direction": direction,
                   "endpoint": other.to_contract()}
        evidence = None
        if relation.usable_as_evidence and other.element_ref is not None and relation.evidence_locations:
            evidence = make_evidence(
                kind="element", document_ids=[other.element_ref.document_id], element_ref=other.element_ref,
                snapshot_id=scope.snapshot_id, source_locations=relation.evidence_locations,
                excerpt=f"{relation.relation_type.value}: {other.element_ref.element_id}",
                provenance=relation.provenance, quality_status="accepted")
        items.append(Item(evidence=evidence, content=content, confidence=relation.provenance.confidence))
    return items
