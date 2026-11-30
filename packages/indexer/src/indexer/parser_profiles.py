"""Named parser connections; credentials remain server-side."""

import json
import re
from pathlib import Path

from indexer.artifact_store import atomic_json
from indexer.settings import ServerSettings, values

FIELDS = ("parser_provider", "parser_base_url", "parser_api_key", "parser_model", "parser_mode", "parser_options", "parser_sync_timeout")


class ParserProfiles:
    def __init__(self, root: Path):
        self.path = root / "parser-profiles.json"
        self.state_path = root / "parser-profile-state.json"

    def active_id(self):
        if not self.state_path.exists():
            return None
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        return data.get("active_profile_id") if isinstance(data, dict) else None

    def set_active(self, profile_id):
        atomic_json(self.state_path, {"active_profile_id": profile_id})

    def read(self):
        if not self.path.exists():
            return {}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or any(not isinstance(v, dict) for v in data.values()):
            raise ValueError("저장된 파서 목록을 확인할 수 없습니다")
        return data

    def list(self, config):
        current = values(config)
        active_id = self.active_id()
        return [{**{k: v for k, v in row.items() if k != "parser_api_key"},
                 "profile_id": profile_id, "api_key_configured": bool(row["parser_api_key"]),
                 "active": profile_id == active_id if active_id is not None else all(row.get(k) == current[k] for k in FIELDS),
                 "applied": all(row.get(k) == current[k] for k in FIELDS)}
                for profile_id, row in self.read().items()]

    def save(self, profile_id, data, config):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", profile_id):
            raise ValueError("파서 ID를 확인해 주세요")
        if set(data) - {*FIELDS, "name"}:
            raise ValueError("알 수 없는 파서 설정입니다")
        name = data.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 128:
            raise ValueError("파서 이름을 확인해 주세요")
        profiles = self.read()
        old = profiles.get(profile_id, {})
        merged = {**{k: getattr(config, k) for k in FIELDS}, **old, **data}
        checked = ServerSettings.model_validate(values(config) | {k: merged[k] for k in FIELDS}).model_dump()
        if not checked["parser_provider"]:
            raise ValueError("파서 제공자를 선택해 주세요")
        profiles[profile_id] = {"name": name.strip(), **{k: checked[k] for k in FIELDS}}
        atomic_json(self.path, profiles)
        return next(row for row in self.list(config) if row["profile_id"] == profile_id)

    def delete(self, profile_id):
        profiles = self.read()
        if profile_id not in profiles:
            raise ValueError("파서를 찾을 수 없습니다")
        del profiles[profile_id]
        atomic_json(self.path, profiles)
        if self.active_id() == profile_id:
            self.set_active(None)


ENVIRONMENT_PROFILE_ID = "environment"


def _connection(row):
    return row.get("parser_provider"), row.get("parser_base_url")


def applied_profile_id(sources, active_id, current):
    """The profile whose connection and credential the running parser uses, or None when none matches.

    `sources` maps profile ids (and `environment`) to stored parser fields; `current` holds the applied fields.
    """
    row = sources.get(active_id) if active_id is not None else None
    if row is None or _connection(row) != _connection(current):
        return None
    return active_id if row.get("parser_api_key", "") == current.get("parser_api_key", "") else None


def resolve_credential(sources, provider, base_url, profile_id, current=None):
    """Credential of a saved parser connection, looked up by the profile id recorded in the job snapshot.

    Snapshots without a profile id (saved before it was recorded) may use a credential only when every
    connection with the same provider and URL has the same one; otherwise the choice would be arbitrary and
    could send another profile's credential, so a `ValueError` asks for a new parse instead.
    """
    if profile_id is not None:
        row = sources.get(profile_id)
        if row is None or _connection(row) != (provider, base_url):
            raise ValueError("이전 작업의 파서 연결을 찾을 수 없습니다. 원래 파서를 다시 등록하거나 새로 파싱해 주세요")
        return row.get("parser_api_key", "")
    rows = [*sources.values(), *([current] if current else [])]
    keys = {row.get("parser_api_key", "") for row in rows if _connection(row) == (provider, base_url)}
    if len(keys) > 1:
        raise ValueError("이전 작업에 쓴 파서 연결을 하나로 정할 수 없습니다. 원래 파서를 선택하거나 새로 파싱해 주세요")
    return next(iter(keys), "")
