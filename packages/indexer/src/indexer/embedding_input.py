"""Text budget rules shared by representation building (`element_types.represent`), the embedding input of a
representation (`search.embedding`) and the embedding space identity (`model_gateway.embedding`).

Leaf module: imports nothing from `indexer`.
"""
import re
from unicodedata import normalize as unicode_normalize

PREPROCESSING_VERSION = "nfc-structure-v3"
# How a representation becomes embedding inputs (`search.embedding.embedding_parts`): its NFC text, whole, or —
# when the space's model cannot take it (`max_input_bytes`, UTF-8 bytes of the model setting) — split at word
# boundaries into consecutive parts without overlap or loss, one vector each. Part of every `embedding_contract`.
EMBEDDING_INPUT_RULE = "representation-parts-v2"


def embedding_text(text: str) -> str:
    return unicode_normalize("NFC", text).strip()


def byte_size(text: str) -> int:
    return len(text.encode("utf-8"))


def context_prefix(text: str, budget: int) -> str:
    text = embedding_text(text)
    encoded = text.encode("utf-8")
    if len(encoded) <= budget:
        return text
    if budget < 7:
        return encoded[:max(0, budget)].decode("utf-8", "ignore").rstrip()
    # Units and qualifiers often appear at the end of a table caption.
    half = (budget - 5) // 2
    return (
        encoded[:half].decode("utf-8", "ignore").rstrip()
        + " … "
        + encoded[-half:].decode("utf-8", "ignore").lstrip()
    )


def heading_prefix(path, budget=None):
    """The heading path; with a byte `budget`, each heading level is preserved when the path exceeds it."""
    parts = [embedding_text(part) for part in path if part and embedding_text(part)]
    whole = ' > '.join(parts)
    if budget is None or byte_size(whole) <= budget:
        return whole
    if not parts or budget < 1:
        return ''
    separator_cost = 3 * (len(parts) - 1)
    if separator_cost >= budget:
        return context_prefix(whole, budget)
    remaining = budget - separator_cost
    limits = [byte_size(part) for part in parts]
    allocations = [0] * len(parts)
    pending = set(range(len(parts)))
    while pending and remaining:
        share = max(1, remaining // len(pending))
        for index in sorted(pending):
            amount = min(share, limits[index] - allocations[index], remaining)
            allocations[index] += amount
            remaining -= amount
            if allocations[index] >= limits[index]:
                pending.remove(index)
            if not remaining:
                break
    return ' > '.join(filter(None, (context_prefix(part, allowance) for part, allowance in zip(parts, allocations, strict=True))))


def split_text_ranges(text: str, *, chars: int | None = None, max_bytes: int | None = None, overlap: int = 0):
    """Yield text and offsets in the NFC-normalized input, with word-safe overlap. `chars` and `max_bytes` bound
    each part (None: no bound of that kind)."""
    source = embedding_text(text)
    start = 0
    while start < len(source):
        remaining = source[start:]
        limited = remaining[:chars] if chars is not None else remaining
        if max_bytes is not None:
            limited = limited.encode('utf-8')[:max_bytes].decode('utf-8', 'ignore')
        if not limited:
            raise ValueError('Insufficient input budget for one character')
        if len(limited) == len(remaining):
            yield remaining, start, len(source)
            return
        boundaries = list(re.finditer(r'\s+', limited))
        end = (boundaries[-1].start() if boundaries and boundaries[-1].start() >= len(limited) // 2
               else len(limited))
        # If the limit falls in a normal word, prefer its preceding boundary.
        if (end == len(limited) and end < len(remaining) and not remaining[end].isspace()
                and boundaries and boundaries[-1].start() > 0):
            end = boundaries[-1].start()
        part = remaining[:end].rstrip()
        if not part:
            raise ValueError('Insufficient input budget for non-whitespace text')
        end = len(part)
        yield part, start, start + end
        desired = max(0, end - min(overlap, end // 4))
        if desired and not remaining[desired - 1].isspace() and not remaining[desired].isspace():
            boundary = re.search(r'\s+', remaining[desired:end])
            desired = desired + boundary.end() if boundary else end
        if desired == 0 and overlap == 0:
            desired = end
        # Ensure progress even if no word boundary exists in an oversized token.
        desired = max(1, desired)
        while desired < len(remaining) and remaining[desired].isspace():
            desired += 1
        start += desired


def split_text(text: str, *, chars: int | None = None, max_bytes: int | None = None, overlap: int = 0):
    for part, _, _ in split_text_ranges(text, chars=chars, max_bytes=max_bytes, overlap=overlap):
        yield part
