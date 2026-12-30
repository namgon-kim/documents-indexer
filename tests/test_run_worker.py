"""The processes that only answer questions (`run-worker`, `scripts.evaluate`) check approval; they never assess, so
they take no security base instructions (contract 3.13)."""
from types import SimpleNamespace

from indexer.agent import cli
from indexer.store.registry.memory import MemoryModelRegistryStore

from scripts import evaluate
from tests.support.ingestion import docx_bytes, memory_world


def test_run_worker_starts_without_base_instructions_and_withholds_what_is_not_approved(request, monkeypatch,
                                                                                        tmp_path):
    world = memory_world(request)
    approved = world.upload(docx_bytes("교육혁신 전략을 수립한다."), name="a.docx").document_id
    pending = world.upload(docx_bytes("기밀 교육혁신 전략 문서"), name="p.docx").document_id  # sensitive, User-owned
    world.run()
    built = {}

    def assemble_agent(stores, search, security, gateway):
        built.update(search=search, security=security)
        return SimpleNamespace(work_once=lambda owner: False)

    monkeypatch.setattr(cli, "Database", SimpleNamespace(from_url=lambda url: SimpleNamespace(close=lambda: None)))
    monkeypatch.setattr(cli, "migrate", lambda db: None)
    monkeypatch.setattr(cli, "postgres_stores", lambda db, root, vectors=None: world.stores)
    monkeypatch.setattr(cli, "PostgresModelRegistryStore", lambda db: MemoryModelRegistryStore(world.stores.db))
    monkeypatch.setattr(cli, "assemble_agent", assemble_agent)

    assert cli.main(["--objects-root", str(tmp_path / "objects"), "--qdrant-url", "", "--once"]) == 0
    assert built["security"].provisionable(approved) and not built["security"].provisionable(pending)


def test_the_evaluation_takes_no_base_instructions():
    args = evaluate.parse_args(["cases.json", "--context", "context.json", "--objects-root", "objects"])
    assert not hasattr(args, "base_instructions")
