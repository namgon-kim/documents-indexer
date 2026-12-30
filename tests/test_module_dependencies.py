"""Plan F-01/2.2: enforce contract 11.2 call directions. Rules grow as packages are added."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "packages" / "indexer" / "src" / "indexer"
FORBIDDEN = {
    "contract": ("indexer.",),  # contract may only import itself
    "store": ("indexer.access", "indexer.agent", "indexer.tools", "indexer.api", "indexer.ingestion",
              "indexer.security"),
    "agent": ("indexer.ingestion.workers", "indexer.ingestion.routes", "indexer.ingestion.routing"),
    "model_registry": ("indexer.model_gateway",),  # contract 11.2: model_gateway → model_registry only
}


def imports(path, root=ROOT):
    """The modules a file imports, absolute: a relative import is resolved against the file's own package."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            yield node.module
        elif isinstance(node, ast.ImportFrom):
            package = [root.name, *path.relative_to(root).parts[:-1]]
            base = package[:len(package) - node.level + 1]
            for name in [node.module] if node.module else [alias.name for alias in node.names]:
                yield ".".join([*base, name])


def test_relative_imports_are_seen_as_the_modules_they_name(tmp_path):
    root = tmp_path / "indexer"
    (root / "store" / "jobs").mkdir(parents=True)
    module = root / "store" / "jobs" / "memory.py"
    module.write_text("from .interface import A\nfrom ...agent import runtime\nfrom ... import tools\n")
    assert list(imports(module, root)) == ["indexer.store.jobs.interface", "indexer.agent", "indexer.tools"]


def test_module_dependency_directions():
    violations = []
    for package, prefixes in FORBIDDEN.items():
        for path in (ROOT / package).rglob("*.py") if (ROOT / package).exists() else ():
            for name in imports(path):
                if package == "contract" and name.startswith("indexer.contract"):
                    continue
                if any(name.startswith(prefix) for prefix in prefixes):
                    violations.append(f"{path.relative_to(ROOT)} -> {name}")
    assert not violations, violations


# Allow-lists for packages whose contract 11.2 edges are known in full. Own-package imports are always allowed.
# `indexer.deadline` is a leaf (it imports only the contract): the tool call's deadline, read by store.db, search
# and model_gateway under a tool call (6.1 `deadline_ms`), and the run's absolute deadline the agent sets around
# its steps for the model work they reach (#61 review R05). `indexer.embedding_input` is a leaf too (text budget
# rules: the security assessor splits content larger than the model's input with them, #61 review R09).
# `indexer.failures` is a leaf (contract, contracts, observability): how a caught exception is classified (1.8).
# `indexer.observability` is a leaf too: the one way every module logs (plan F-11).
ALLOWED = {
    "access": ("indexer.contract", "indexer.store.documents", "indexer.store.security"),
    "model_registry": ("indexer.observability", "indexer.contract", "indexer.store.registry", "indexer.store.errors", "indexer.store.base"),
    # Gateway: the registry and the existing provider clients its adapters wrap (plan F-06).
    "model_gateway": ("indexer.observability", "indexer.contract", "indexer.model_registry", "indexer.parsing", "indexer.embedding_input",
                      "indexer.contracts", "indexer.deadline"),
    "observability": ("indexer.contract",),
    "converter": (),  # runs alone in its image: the standard library only
    # Contract 11.2 security → store.security, model_gateway; plus access (document_approval, plan I-02), the
    # owner and data policy of the document (store.documents).
    "security": ("indexer.observability", "indexer.contract", "indexer.access", "indexer.model_gateway",
                 "indexer.store.security", "indexer.store.documents", "indexer.store.base", "indexer.store.errors",
                 "indexer.store.lease", "indexer.deadline", "indexer.embedding_input", "indexer.failures"),
    "element_types": ("indexer.contract", "indexer.embedding_input"),
    # Table datasets (design table-datasets §2): `tables` holds pure functions over the contract; `datasets`
    # builds, catalogs and queries them.
    "tables": ("indexer.contract",),
    "datasets": ("indexer.observability", "indexer.contract", "indexer.tables", "indexer.store", "indexer.deadline",
                 "indexer.failures"),
    # Contract 11.2 ingestion.scheduler → workers → element_types, routes → model_gateway, security (upload
    # assessment), store.*; plus access (change requests and duplicate candidates, plan F-05) and the existing
    # local readers reused as logic pieces (inspection, office_inspection, native extraction, parse request, the
    # reading of a parsed image).
    "ingestion": ("indexer.observability", "indexer.contract", "indexer.element_types", "indexer.store", "indexer.security",
                  "indexer.access", "indexer.model_gateway", "indexer.inspection", "indexer.office_inspection",
                  "indexer.parsing.native_documents", "indexer.parsing.xlsx_stream", "indexer.parsing.xlsx_pictures", "indexer.parsing.office_text_package",
                  "indexer.parsing.contracts",
                  "indexer.parsing.text_encoding", "indexer.parsing.delimited", "indexer.parsing.tiff_pages", "indexer.parsing.pdfium",
                  "indexer.parsing.visual",
                  "indexer.parsing.office_converter",  # the client of the isolated converter (contract 3.6)
                  "indexer.contracts",
                  "indexer.search", "indexer.xlsx_structure", "indexer.datasets", "indexer.tables", "indexer.failures"),
    # Contract 11.2 search → store.publication, store.model, access; model_gateway (query encoders, reranking,
    # document embeddings), security (pre-provision checks before reranking), element_types (`represent`).
    "search": ("indexer.observability", "indexer.contract", "indexer.element_types", "indexer.embedding_input", "indexer.store",
               "indexer.access", "indexer.security", "indexer.model_gateway", "indexer.deadline", "indexer.failures"),
    # Contract 11.2 tools → search, store.model, store.publication, store.documents, access; security (pre-provision
    # checks of returned content, F-10), element_types (capabilities of read views).
    "tools": ("indexer.observability", "indexer.contract", "indexer.search", "indexer.store", "indexer.access", "indexer.security",
              "indexer.element_types", "indexer.deadline", "indexer.datasets", "indexer.failures"),
    # Contract 11.2 agent → tools, store.runs (and the snapshot-side reads of 7.6 coverage: store.publication,
    # store.model), model_gateway, security (query-time checks), access; search for the read snapshot of a new
    # run (4.4). The `run-worker` entrypoint (`agent.cli`) takes the stores and query services of `ingestion.assembly`.
    "agent": ("indexer.observability", "indexer.contract", "indexer.tools", "indexer.store", "indexer.model_gateway", "indexer.security",
              "indexer.access", "indexer.search", "indexer.ingestion.assembly",
              "indexer.datasets", "indexer.deadline", "indexer.failures"),
}


def test_only_the_run_worker_entrypoint_wires_ingestion_services():
    """Contract 11.2: the agent reaches ingestion only through `ReprocessRequest`; the entrypoint is wiring."""
    violations = [f"{path.relative_to(ROOT)} -> {name}" for path in (ROOT / "agent").rglob("*.py")
                  if path.name != "cli.py" for name in imports(path) if name.startswith("indexer.ingestion")]
    assert not violations, violations


def test_module_dependency_allow_lists():
    violations = []
    for package, prefixes in ALLOWED.items():
        own = f"indexer.{package}"
        for path in (ROOT / package).rglob("*.py") if (ROOT / package).exists() else ():
            for name in imports(path):
                if name.startswith("indexer") and not name.startswith((own, *prefixes)):
                    violations.append(f"{path.relative_to(ROOT)} -> {name}")
    assert not violations, violations


PROVIDER_INTERNALS = ("indexer.model_gateway.adapters", "indexer.model_registry.secrets")


def test_provider_adapters_and_credentials_stay_in_registry_and_gateway():
    """Plan 2.2: provider adapters and credentials are used only inside model_registry and model_gateway."""
    violations = []
    for path in ROOT.rglob("*.py"):
        package = path.relative_to(ROOT).parts[0]
        if package in {"model_registry", "model_gateway"}:
            continue
        violations += [f"{path.relative_to(ROOT)} -> {name}" for name in imports(path)
                       if name.startswith(PROVIDER_INTERNALS)]
    assert not violations, violations


# Plan 2.2 / F-10: only `security` checks whether content was assessed and records assessments and decisions.
# A name-based import check is not enough (any module holding a store object could call it), so every call site
# of these store methods is located in the syntax tree.
SECURITY_RECORD_METHODS = {"record_assessment", "record_decision"}
APPS = ROOT.parents[3] / "apps"


def security_store_calls(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
            if name in SECURITY_RECORD_METHODS:
                yield node.lineno, name


def test_only_security_records_and_checks_assessments():
    violations = []
    for path in [*ROOT.rglob("*.py"), *APPS.rglob("*.py")]:
        relative = path.relative_to(ROOT) if path.is_relative_to(ROOT) else None
        if relative is not None and relative.parts[0] in {"security", "store"}:
            continue
        violations += [f"{path}:{line} {name}" for line, name in security_store_calls(path)]
    assert not violations, violations


def test_security_call_check_sees_calls(tmp_path):
    sample = tmp_path / "sample.py"
    sample.write_text("store.security.record_assessment(a, 1, s)\nstore.record_decision(d)\n", encoding="utf-8")
    assert [name for _, name in security_store_calls(sample)] == ["record_assessment", "record_decision"]
