"""Issue #15: the CI gate (`scripts/tests_already_passed.py`) skips a develop push of the sync repository, and in
the upstream repository only what it can prove was tested."""
import subprocess

import pytest

from scripts import tests_already_passed as gate

UPSTREAM, SYNC = "org/upstream", "someone/sync"
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
       "-c", "core.hooksPath=/dev/null"]


class Repo:
    def __init__(self, root):
        self.root = root
        self.git("init", "-q", "-b", "develop")
        self.commit("base")

    def git(self, *args: str) -> str:
        return subprocess.run([*GIT, *args], cwd=self.root, check=True, capture_output=True,
                              text=True).stdout.strip()

    def commit(self, name: str) -> str:
        (self.root / name).write_text(name, encoding="utf-8")
        self.git("add", name)
        self.git("commit", "-q", "-m", name)
        return self.git("rev-parse", "HEAD")

    def merge(self, *, base_moves: bool = False) -> str:
        """Merge a feature branch into develop (`--no-ff`, as a pull request merge); returns the merged commit."""
        self.git("switch", "-q", "-c", "feature")
        merged = self.commit("feature")
        self.git("switch", "-q", "develop")
        if base_moves:
            self.commit("other")
        self.git("merge", "-q", "--no-ff", "-m", "merge", "feature")
        return merged

    def tree(self) -> str:
        return self.git("rev-parse", "HEAD^{tree}")


def proof(tree: str, head_sha: str, *, fork: bool = False, run: int = 1) -> dict:
    return {"name": gate.PREFIX + tree, "workflow_run": {
        "id": run, "repository_id": 1, "head_repository_id": 2 if fork else 1, "head_sha": head_sha}}


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


def decide(repo, proofs: dict[str, list[dict]], repository: str = UPSTREAM,
           conclusions: dict[int, str | None] | None = None) -> bool:
    """`conclusions`: run id → conclusion of its latest attempt (a run not named: successful)."""
    def artifacts(where, name, token):
        return [found for found in proofs.get(where, []) if found["name"] == name]

    return gate.decide(repository=repository, upstream=UPSTREAM, sync_repository=SYNC, token="t",
                       git=repo.git, artifacts=artifacts,
                       conclusion=lambda where, run, token: (conclusions or {}).get(run, "success"))[0]


def test_a_merge_of_a_tested_identical_tree_is_skipped(repo):
    merged = repo.merge()
    assert decide(repo, {UPSTREAM: [proof(repo.tree(), merged)]})


def test_a_merge_without_a_successful_run_is_tested(repo):
    """A failed or missing run uploads no proof; a proof of another commit or of a fork's run does not count."""
    merged = repo.merge()
    assert not decide(repo, {})
    assert not decide(repo, {UPSTREAM: [proof(repo.tree(), "0" * 40)]})
    assert not decide(repo, {UPSTREAM: [proof(repo.tree(), merged, fork=True)]})


def test_a_proof_counts_only_while_its_run_stands_as_successful(repo):
    """The artifact of an earlier attempt outlives a re-run that failed or has not concluded."""
    merged = repo.merge()
    proofs = {UPSTREAM: [proof(repo.tree(), merged, run=1)]}
    for conclusion in ("failure", "cancelled", None):
        assert not decide(repo, proofs, conclusions={1: conclusion})
    proofs[UPSTREAM].append(proof(repo.tree(), merged, run=2))  # another run of the same commit succeeded
    assert decide(repo, proofs, conclusions={1: "failure"})


def test_a_merge_that_changed_the_tree_is_tested(repo):
    merged = repo.merge(base_moves=True)
    assert not decide(repo, {UPSTREAM: [proof(repo.tree(), merged)]})


def test_a_direct_push_is_tested(repo):
    pushed = repo.commit("direct")
    assert not decide(repo, {UPSTREAM: [proof(repo.tree(), pushed)]})


def test_a_develop_push_of_the_sync_repository_is_skipped_without_a_proof(repo):
    repo.commit("direct")
    assert decide(repo, {}, SYNC)


def test_another_repository_is_tested(repo):
    merged = repo.merge()
    assert not decide(repo, {UPSTREAM: [proof(repo.tree(), merged)]}, "someone/fork")


def test_a_failed_request_is_tested(monkeypatch, capsys):
    def refuse(**_):
        raise OSError("unreachable")

    monkeypatch.setattr(gate, "decide", refuse)
    monkeypatch.setenv("GITHUB_REPOSITORY", UPSTREAM)
    monkeypatch.setenv("SYNC_REPOSITORY", SYNC)
    monkeypatch.setenv("UPSTREAM", UPSTREAM)
    gate.main()
    assert capsys.readouterr().out == "skip=false\n"
