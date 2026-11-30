import json
import stat

import pytest
from indexer.parser_profiles import resolve_credential
from indexer.parsing.contracts import ParserConfig, parser_config_snapshot, restore_parser_config

from scripts.scrub_parser_secrets import scrub


def test_snapshot_excludes_credential_and_restore_uses_current_one():
    snapshot = parser_config_snapshot(ParserConfig("upstage", "https://p.test", "secret", model="m", profile_id="a"))
    assert "api_key" not in snapshot and snapshot["profile_id"] == "a"
    asked = []
    restored = restore_parser_config({**snapshot, "api_key": "stale"},
                                     lambda provider, url, profile_id: asked.append(profile_id) or "current")
    assert restored.api_key == "current" and restored.model == "m" and restored.profile_id == "a"
    assert asked == ["a"]


def test_resolve_credential_by_profile_id_never_borrows_another_profile():
    sources = {"a": {"parser_provider": "upstage", "parser_base_url": "https://p.test", "parser_api_key": "key-a"},
               "b": {"parser_provider": "upstage", "parser_base_url": "https://p.test", "parser_api_key": "key-b"}}
    assert resolve_credential(sources, "upstage", "https://p.test", "a") == "key-a"
    assert resolve_credential(sources, "upstage", "https://p.test", "b") == "key-b"
    with pytest.raises(ValueError):  # the recorded profile is gone: no fallback to another credential
        resolve_credential({"b": sources["b"]}, "upstage", "https://p.test", "a")
    with pytest.raises(ValueError):  # the recorded profile now points elsewhere
        resolve_credential(sources | {"a": sources["a"] | {"parser_base_url": "https://q.test"}},
                           "upstage", "https://p.test", "a")


def test_resolve_credential_without_profile_id_needs_one_unambiguous_match():
    a = {"parser_provider": "upstage", "parser_base_url": "https://p.test", "parser_api_key": "key-a"}
    other = {"parser_provider": "paddle_vl", "parser_base_url": "https://q.test", "parser_api_key": "key-q"}
    assert resolve_credential({"a": a, "q": other}, "upstage", "https://p.test", None) == "key-a"
    assert resolve_credential({"a": a, "a2": dict(a)}, "upstage", "https://p.test", None) == "key-a"  # same key
    assert resolve_credential({"q": other}, "upstage", "https://p.test", None) == ""
    with pytest.raises(ValueError):
        resolve_credential({"a": a, "b": a | {"parser_api_key": "key-b"}}, "upstage", "https://p.test", None)
    with pytest.raises(ValueError):  # the current connection counts as a candidate too
        resolve_credential({"a": a}, "upstage", "https://p.test", None, a | {"parser_api_key": "key-c"})


def test_scrub_removes_stored_credentials_only_when_applied(tmp_path):
    path = tmp_path / "documents" / "d" / "jobs" / "j" / "parser_config.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"config": {"provider": "upstage", "base_url": "u", "api_key": "secret"}}))
    path.chmod(0o600)
    assert scrub(tmp_path, apply=False) == (1, 0)
    assert "secret" in path.read_text()
    assert scrub(tmp_path, apply=True) == (1, 1)
    data = json.loads(path.read_text())
    assert "api_key" not in data["config"] and data["config"]["provider"] == "upstage"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert scrub(tmp_path, apply=True) == (0, 0)
