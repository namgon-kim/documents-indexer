"""The Qdrant of the tests: the server named by INDEXER_TEST_QDRANT_URL, else Qdrant's local in-process mode."""
import os
import uuid

import pytest
from qdrant_client import QdrantClient

# Creating or deleting a collection on a loaded server takes far longer than the client's default 5 s.
TIMEOUT_SECONDS = 60


def qdrant_space(request) -> tuple[QdrantClient, str]:
    """A client and a collection prefix of the caller's own. The collections under the prefix are deleted after
    the test, so tests and parallel workers share nothing on one server. In GitHub Actions the server is
    required: a missing or misnamed variable fails instead of passing on local mode."""
    url = os.environ.get("INDEXER_TEST_QDRANT_URL")
    if not url and os.environ.get("GITHUB_ACTIONS") == "true":
        pytest.fail("INDEXER_TEST_QDRANT_URL is not set")
    client = QdrantClient(url=url, timeout=TIMEOUT_SECONDS) if url else QdrantClient(":memory:")
    prefix = f"t{uuid.uuid4().hex}_"

    def cleanup() -> None:
        try:
            for collection in client.get_collections().collections:
                if collection.name.startswith(prefix):
                    client.delete_collection(collection.name)
        finally:
            client.close()

    request.addfinalizer(cleanup)
    return client, prefix
