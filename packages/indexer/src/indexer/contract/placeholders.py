"""Stand-ins for types whose contract sections are not implemented yet, plus re-exports of landed ones.

Each alias keeps the contract type name so it can be replaced in place when its section lands. `CategorySegment`
(3.3) and `CheckType` (7.4) are still unvalidated stand-ins. `ElementType`, `RegionStatus`, `RouteId` (`enums`),
`SourceUnitKind` and `EvidenceKind` (`source_units`) have landed and are re-exported for existing imports.
"""
from typing import Any, NewType

from indexer.contract.enums import ElementType, RegionStatus, RouteId
from indexer.contract.source_units import EvidenceKind, SourceUnitKind

CategorySegment = dict[str, Any]  # 3.3 { category, source_unit_ids, confidence }
CheckType = NewType("CheckType", str)  # 7.4

__all__ = ["CategorySegment", "CheckType", "ElementType", "EvidenceKind", "RegionStatus", "RouteId", "SourceUnitKind"]
