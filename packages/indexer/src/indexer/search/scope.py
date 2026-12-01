"""The representation scope every channel applies before generating candidates (contract 4.9 사전 필터, 5.3).

`publication_ids` is the exact set of visible publications (one per document) that passed the access filter and
the document-level search filter for this call; the other fields are the representation and membership
conditions of `SearchFilter` and `representation_kinds`. Channels never see documents outside it.
"""
from dataclasses import dataclass

from indexer.contract.search import Representation, RepresentationMembership


@dataclass(frozen=True)
class Scope:
    publication_ids: tuple[str, ...]
    kinds: tuple[str, ...] | None = None
    element_types: tuple[str, ...] | None = None
    page_range: tuple[int, int] | None = None
    quality_statuses: tuple[str, ...] | None = None
    section_element_ids: tuple[str, ...] | None = None
    include_excluded: bool = False  # representations `excluded_from_fact_search` (5.1)

    @property
    def needs_membership_ids(self) -> bool:
        """Conditions a vector payload does not carry (membership quality, section ids)."""
        return self.quality_statuses is not None or self.section_element_ids is not None


def representation_allowed(scope: Scope, item: Representation) -> bool:
    if item.excluded_from_fact_search and not scope.include_excluded:
        return False
    if scope.kinds is not None and item.kind.value not in scope.kinds:
        return False
    if scope.element_types is not None and str(item.element_type) not in scope.element_types:
        return False
    if scope.section_element_ids is not None and item.section_element_id not in scope.section_element_ids:
        return False
    if scope.page_range is not None:
        start, end = scope.page_range
        if not any(start <= page <= end for page in item.page_numbers or ()):
            return False
    return True


def allowed(scope: Scope, item: Representation, member: RepresentationMembership) -> bool:
    return (member.publication_id in scope.publication_ids and representation_allowed(scope, item)
            and (scope.quality_statuses is None or member.quality_status.value in scope.quality_statuses))
