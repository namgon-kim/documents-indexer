"""Stand-ins for types whose contract sections are not implemented yet.

Each alias keeps the contract type name so it can be replaced in place when its section lands.
Values are not validated against the contract enumerations until then. `SourceUnitKind` (3.2) and
`EvidenceKind` (3.4) have landed in `source_units` and are re-exported here for existing imports.
"""
from typing import Any, NewType

from indexer.contract.source_units import EvidenceKind, SourceUnitKind

ElementType = NewType("ElementType", str)  # 2.3 (enum with stored-record fallback, contract 0.4)
CategorySegment = dict[str, Any]  # 3.3 { category, source_unit_ids, confidence }
RegionStatus = NewType("RegionStatus", str)  # 3.5
RouteId = NewType("RouteId", str)  # 3.6
CheckType = NewType("CheckType", str)  # 7.4

__all__ = ["CategorySegment", "CheckType", "ElementType", "EvidenceKind", "RegionStatus", "RouteId", "SourceUnitKind"]
