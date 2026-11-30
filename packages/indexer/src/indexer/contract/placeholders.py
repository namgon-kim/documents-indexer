"""Stand-ins for types whose contract sections are not implemented yet.

Each alias keeps the contract type name so it can be replaced in place when its section lands.
Values are not validated against the contract enumerations until then.
"""
from typing import Any, NewType

ElementType = NewType("ElementType", str)  # 2.3 (enum with stored-record fallback, contract 0.4)
SourceUnitKind = NewType("SourceUnitKind", str)  # 3.2
CategorySegment = dict[str, Any]  # 3.3 { category, source_unit_ids, confidence }
EvidenceKind = NewType("EvidenceKind", str)  # 3.4
RegionStatus = NewType("RegionStatus", str)  # 3.5
RouteId = NewType("RouteId", str)  # 3.6
CheckType = NewType("CheckType", str)  # 7.4
