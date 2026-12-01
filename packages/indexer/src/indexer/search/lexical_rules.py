"""Lexical channel ranking (plan P-10: the PoC `bm25_index` rules over any lexical engine).

The engine answers four kinds of bounded candidate queries inside a search scope (`LexicalEngine.run`):
`words` (any query word), `phrases` (identifier token sequences, also in full-width form), `substrings` (case
and width folded substrings: identifiers and words of three or more characters, Korean partial trigrams) and
`prefixes` (short words as prefixes). Ranks of the channels are fused (RRF) and the candidates re-scored by how
much of the query they cover; identifiers in the query always come first (5.5 `prioritize_identifiers`).
"""
import re
import sqlite3
import unicodedata
from collections.abc import Callable, Sequence
from typing import Literal, Protocol

from indexer.embedding_input import embedding_text
from indexer.search.fusion import reciprocal_rank_fusion

_IDENTIFIER = re.compile(r'(?<![A-Za-z0-9_.‐‑–-])(?:[A-Za-z]*\d+[A-Za-z0-9]*|[A-Za-z]{1,20})(?:\s*[-‐‑–]\s*[A-Za-z0-9]+|\.[A-Za-z0-9]+)+(?![A-Za-z0-9_]|[-‐‑–]\s*[A-Za-z0-9]|\.[A-Za-z0-9])')
IDENTIFIER = _IDENTIFIER
_SEPARATOR = re.compile(r'\s*([-‐‑–.])\s*')
_HANGUL4 = re.compile(r'[가-힣]{4,}')
MAX_IDENTIFIERS = 64
MAX_GRAMS = 64

QueryKind = Literal["words", "phrases", "substrings", "prefixes"]


def fold(text: str) -> str:
    """Case and width folding of the substring channels (NFKC + casefold)."""
    return unicodedata.normalize("NFKC", text).casefold()


def skeleton(text: str) -> str:
    """Letters and digits of the folded text: the superset key of every exact-match normalization."""
    return "".join(char for char in fold(text) if char.isalnum())


def canonical_identifier(value: str) -> str:
    return _SEPARATOR.sub(lambda match: '-' if match.group(1) != '.' else '.',
                          unicodedata.normalize('NFKC', value)).casefold()


def identifiers(text: str) -> list[str]:
    values = [canonical_identifier(match.group())
              for match in _IDENTIFIER.finditer(unicodedata.normalize('NFKC', embedding_text(text)))]
    # A plain decimal is a quantity, not enough evidence of an identifier.
    return [value for value in values if any(character.isdigit() for character in value)
            and ('-' in value or value.count('.') >= 2 or any(character.isalpha() for character in value))]


def prioritize_identifiers[K](keys: Sequence[K], texts: Callable[[K], str], wanted: Sequence[str]) -> list[K]:
    """Stable: candidates holding more of the query's identifiers first (5.5)."""
    if not wanted:
        return list(keys)
    wanted_set = set(wanted)
    return sorted(keys, key=lambda key: -len(wanted_set.intersection(identifiers(texts(key)))))


def words(text: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"[^\W_]+", embedding_text(text), flags=re.UNICODE)))


class LexicalEngine(Protocol):
    def run(self, kind: QueryKind, terms: Sequence[str], limit: int) -> list[tuple[str, str]]:
        """Up to `limit` (representation id, text) pairs matching any term, best first."""


def _wide(value: str) -> str:
    return ''.join(chr(ord(char) + 0xFEE0) if char.isascii() and char.isalnum() else char for char in value)


def lexical_search(engine: LexicalEngine, query: str, limit: int) -> list[tuple[str, float, str]]:
    """(representation id, score, text) best first."""
    if limit < 1:
        return []
    query = embedding_text(query)
    codes = identifiers(query)
    terms = words(query)
    if not terms:
        return []
    channels: list[list[tuple[str, str]]] = [engine.run("words", terms, limit)]
    selected_codes = list(dict.fromkeys(codes))[:MAX_IDENTIFIERS]
    phrases = []
    for code in selected_codes:
        tokens = re.findall(r'[A-Za-z0-9]+', code)
        phrases += [' '.join(tokens), ' '.join(_wide(token) for token in tokens)]
    if phrases:
        channels.append(engine.run("phrases", list(dict.fromkeys(phrases)), limit))
    substring_codes = [code for code in selected_codes if len(code) >= 3]
    if substring_codes:
        channels.append(engine.run("substrings", substring_codes, limit))
    long = [term for term in terms if len(term) >= 3]
    short = [term for term in terms if len(term) < 3]
    if long:
        channels.append(engine.run("substrings", long, limit))
    if short:
        channels.append(engine.run("prefixes", short, limit))
    # Korean partial evidence is supplementary, not stemming: several trigrams of a long word must match.
    groups = [{term[i:i + 3] for i in range(len(term) - 2)} for term in terms if _HANGUL4.fullmatch(term)]
    grams = list(dict.fromkeys(gram for group_term in terms if _HANGUL4.fullmatch(group_term)
                               for gram in (group_term[i:i + 3] for i in range(len(group_term) - 2))))
    if len(grams) > MAX_GRAMS:
        grams = [grams[index * (len(grams) - 1) // (MAX_GRAMS - 1)] for index in range(MAX_GRAMS)]
    if len(grams) >= 2:
        chosen = set(grams)
        partial = [(key, text) for key, text in engine.run("substrings", grams, limit)
                   if any(sum(gram in embedding_text(text) for gram in group & chosen) >= 2 for group in groups)]
        if partial:
            channels.append(partial)
    texts = {key: text for channel in channels for key, text in channel}
    if not texts:
        return []
    # Scores of different queries are not comparable: fuse ranks, then favour how much of the query each
    # candidate covers (longer matched terms weigh more); identifiers first.
    ranks = reciprocal_rank_fusion([[key for key, _ in channel] for channel in channels], len(texts))
    total = sum(len(term) for term in terms)
    covered_terms: dict[str, set[int]] = {key: set() for key, _ in ranks}
    with sqlite3.connect(':memory:') as db:
        db.execute("CREATE VIRTUAL TABLE c USING fts5(k UNINDEXED, text, tokenize='unicode61')")
        db.executemany('INSERT INTO c(k, text) VALUES (?, ?)', texts.items())
        for index, term in enumerate(terms):
            match = '"' + term + '"' + ('*' if len(term) < 3 else '')
            for (key,) in db.execute('SELECT k FROM c WHERE c MATCH ?', (match,)):
                covered_terms[key].add(index)
    folded = {key: fold(text) for key, text in texts.items()}
    scored = []
    for key, rank_score in ranks:
        normalized = embedding_text(texts[key])
        covered = 0.0
        for index, term in enumerate(terms):
            if index in covered_terms[key] or (len(term) >= 3 and fold(term) in folded[key]):
                covered += len(term)
            elif _HANGUL4.fullmatch(term):
                term_grams = {term[i:i + 3] for i in range(len(term) - 2)}
                matched = sum(gram in normalized for gram in term_grams)
                if matched >= 2:
                    covered += len(term) * 0.8 * matched / len(term_grams)
        scored.append((key, covered / total + rank_score / 100))
    scored.sort(key=lambda item: (-item[1], item[0]))
    ordered = prioritize_identifiers([key for key, _ in scored], texts.__getitem__, codes)[:limit]
    score_of = dict(scored)
    return [(key, score_of[key], texts[key]) for key in ordered]
