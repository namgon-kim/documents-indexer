"""CI gate (issue #15): may the Checks of a `develop` push be skipped? Prints `skip=true` or `skip=false`.

The proof is an artifact the test job uploads as its last step, named after the file tree it checked out and
tested (`tested-tree-<tree>`; on a pull request that is the tree of the merge with the base). Only a proof made
by a run of the upstream repository's own branches counts, and only while that run stands as successful: the
artifact of an earlier attempt outlives a re-run that failed.

- Sync repository (`develop` is pushed there from the upstream repository): skipped.
- Upstream repository: only a merge commit whose tree is the tree of the merged commit (the second parent),
  with a proof made by a run of that commit. A direct push and a merge that changed the tree are tested.
- Any other repository is tested.

In the upstream repository whatever cannot be shown (no token, a failed request, an unexpected answer) is
`skip=false`.
"""
import json
import os
import subprocess
import sys
import urllib.request
from collections.abc import Callable

PREFIX = "tested-tree-"


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


def get(path: str, token: str) -> dict:
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    request = urllib.request.Request(
        f"{api}{path}", headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def list_artifacts(repository: str, name: str, token: str) -> list[dict]:
    return get(f"/repos/{repository}/actions/artifacts?name={name}&per_page=100", token)["artifacts"]


def run_conclusion(repository: str, run_id: int, token: str) -> str | None:
    """The conclusion of the run's latest attempt (None while it is not concluded)."""
    return get(f"/repos/{repository}/actions/runs/{run_id}", token)["conclusion"]


def proofs(artifacts: list[dict], name: str, head_sha: str) -> list[int]:
    """The runs of the upstream repository's own branches that left this proof for this commit."""
    found = []
    for artifact in artifacts:
        run = artifact.get("workflow_run") or {}
        repository = run.get("repository_id")
        own_branch = repository is not None and run.get("head_repository_id") == repository  # not a fork's run
        if artifact.get("name") == name and own_branch and run.get("head_sha") == head_sha:
            found.append(run["id"])
    return found


def decide(*, repository: str, upstream: str, sync_repository: str, token: str,
           git: Callable[..., str] = git,
           artifacts: Callable[[str, str, str], list[dict]] = list_artifacts,
           conclusion: Callable[[str, int, str], str | None] = run_conclusion) -> tuple[bool, str]:
    if repository == sync_repository:
        return True, "a develop push of the sync repository is not tested"
    if repository != upstream:
        return False, "neither the upstream nor the sync repository"
    tree = git("rev-parse", "HEAD^{tree}")
    name = PREFIX + tree
    parents = git("rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
    if len(parents) != 2:
        return False, "not a merge commit"
    merged = parents[1]
    if git("rev-parse", f"{merged}^{{tree}}") != tree:
        return False, "the merge changed the tree of the merged commit"
    if not token or not any(conclusion(repository, run, token) == "success"
                            for run in proofs(artifacts(repository, name, token), name, merged)):
        return False, "no successful test run of the merged commit on this tree"
    return True, f"tree {tree} passed as {merged}"


def main() -> None:
    try:
        skip, reason = decide(repository=os.environ["GITHUB_REPOSITORY"], upstream=os.environ["UPSTREAM"],
                              sync_repository=os.environ["SYNC_REPOSITORY"],
                              token=os.environ.get("GITHUB_TOKEN", ""))
    except Exception as error:  # noqa: BLE001 - whatever cannot be shown is tested
        skip, reason = False, f"the check failed: {type(error).__name__}"
    print(f"tests_already_passed: {reason}", file=sys.stderr)
    print(f"skip={'true' if skip else 'false'}")


if __name__ == "__main__":
    main()
