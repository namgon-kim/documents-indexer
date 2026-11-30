from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True)
class ParserConfig:
    provider: str
    base_url: str
    api_key: str = field(repr=False)
    model: str = ""
    mode: str = ""
    options: dict[str, str] = field(default_factory=dict)
    sync_timeout: int = 900
    # Named parser connection the credential came from (`parser_profiles`; "environment" for the server's own
    # settings). Not secret; stored in job snapshots so reprocessing resolves the same credential.
    profile_id: str | None = None


def parser_config_snapshot(config: ParserConfig) -> dict[str, Any]:
    """Serializable parser settings without the credential (contract 4.7)."""
    data = asdict(config)
    data.pop("api_key", None)
    return data


def restore_parser_config(data: dict[str, Any], credential_for: Callable[[str, str, str | None], str]
                          ) -> ParserConfig:
    """Rebuild a saved parser config; the credential comes from current settings, never the snapshot.

    `credential_for(provider, base_url, profile_id)` gets the snapshot's profile id (None for snapshots saved
    before profile ids were recorded) and raises `ValueError` when it cannot tell which credential applies.
    """
    values = {key: value for key, value in data.items() if key != "api_key"}
    profile_id = values.get("profile_id")
    return ParserConfig(**values, api_key=credential_for(values["provider"], values["base_url"], profile_id) or "")


@dataclass(frozen=True)
class ParseRequest:
    path: Path
    format: str
    ocr: str = "auto"
    dpi: int | None = None
    page_count: int | None = None
    checkpoint: dict[str, Any] | None = field(default=None, repr=False, compare=False)
    persist: Callable[[str, dict], None] | None = field(default=None, repr=False, compare=False)
    progress: Callable[[int, int | None], None] | None = field(default=None, repr=False, compare=False)
    timeout_seconds: float | None = None


@dataclass(frozen=True)
class ParseResult:
    """Parser elements may include source_location: {kind: xlsx_cell, sheet, cell}
    or {kind: pptx_slide, slide}. Such locations are provider claims, not verified mappings.
    """
    provider: str
    elements: list[dict[str, Any]]
    raw: dict[str, Any]
    failed: set[int] = field(default_factory=set)
    unavailable: set[int] = field(default_factory=set)
    incomplete: bool = False
    terminal_unavailable: set[int] = field(default_factory=set)


class Parser(Protocol):
    def parse(self, request: ParseRequest) -> ParseResult: ...
