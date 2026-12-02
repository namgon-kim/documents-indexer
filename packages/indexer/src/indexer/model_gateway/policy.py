"""Contract 1.7 `DataPolicy` combination for one model call (plan F-06).

The gateway combines the request policy with the policy of every source document of the call input (raw
text and anything derived from it: summaries, evidence excerpts, structured values, past answers). The more
restrictive value wins. A source document whose policy cannot be read counts as `denied` (fail closed).
"""
from collections.abc import Callable, Iterable, Mapping, Sequence

from indexer.contract.base import canonical_hash
from indexer.contract.common import DataPolicy, DocumentId, combine_policies

DocumentPolicies = Callable[[Sequence[DocumentId]], Mapping[DocumentId, DataPolicy]]
UNKNOWN_DOCUMENT_VERSION = "unknown-document"


def combined_policy(*policies: DataPolicy) -> DataPolicy:
    """One policy of several (1.7: the more restrictive wins); one policy is returned as it is."""
    if len(policies) == 1:
        return policies[0]
    return DataPolicy(external_transfer=combine_policies(*policies), policy_version=canonical_hash(
        [[policy.external_transfer, policy.policy_version] for policy in policies]))


def combine_input_policy(request_policy: DataPolicy, source_document_ids: Iterable[DocumentId],
                         document_policies: DocumentPolicies) -> DataPolicy:
    ids = sorted(set(source_document_ids))
    found = document_policies(ids) if ids else {}
    parts = [request_policy]
    versions: list[list[str]] = [["request", request_policy.policy_version]]
    for document_id in ids:
        policy = found.get(document_id)
        if policy is None:
            policy = DataPolicy(external_transfer="denied", policy_version=UNKNOWN_DOCUMENT_VERSION)
        parts.append(policy)
        versions.append([document_id, policy.policy_version])
    if len(parts) == 1:
        return request_policy
    return DataPolicy(external_transfer=combine_policies(*parts),
                      policy_version=canonical_hash({"combined": versions}))


def store_document_policies(documents) -> DocumentPolicies:
    """`DocumentPolicies` over a `DocumentStore` (contract 2.4 stored `data_policy`). Deleted or missing
    documents are left out, so they count as `denied` (`get_document` returns deleted documents too, with
    `deleted_at` set)."""
    def lookup(ids: Sequence[DocumentId]) -> Mapping[DocumentId, DataPolicy]:
        result = {}
        for document_id in ids:
            record = documents.get_document(document_id)
            if record is not None and record.deleted_at is None:
                result[document_id] = record.document.data_policy
        return result
    return lookup
