"""Lexical index implementations (plan P-10 decision: PostgreSQL for runs; an in-process SQLite FTS5 engine
over the memory stores for tests and development).

One entry per representation (immutable, written once, idempotent). Every query takes a `Scope` and applies it
inside the query that generates candidates: PostgreSQL joins the publication memberships and representation
attributes; the memory index fills a scope table it joins.
"""
import sqlite3
import threading
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Protocol

from indexer.contract.search import Representation
from indexer.embedding_input import embedding_text
from indexer.search.lexical_rules import QueryKind, fold, identifiers, skeleton
from indexer.search.scope import Scope, allowed


@dataclass(frozen=True)
class LexicalEntry:
    representation_id: str
    document_id: str
    text: str

    @classmethod
    def of(cls, item: Representation) -> "LexicalEntry":
        return cls(item.representation_id, item.document_id, embedding_text(item.text))


class ScopedLexical(Protocol):
    def run(self, kind: QueryKind, terms: Sequence[str], limit: int) -> list[tuple[str, str]]: ...

    def members(self) -> list[str]:
        """Every representation id in the scope."""

    def scan(self, skeleton_value: str | None, identifier: str | None) -> list[str]:
        """Every representation in the scope whose skeleton contains `skeleton_value` (all when None) and,
        when given, whose identifiers include `identifier`; no ranking, no limit (exact match, 5.4)."""


class LexicalIndex(Protocol):
    def add(self, entries: Sequence[LexicalEntry]) -> None: ...

    def count(self, representation_ids: Collection[str]) -> int: ...

    def remove(self, representation_ids: Collection[str],
               unused: Callable[[Collection[str]], set[str]] | None = None) -> None:
        """Delete entries; with `unused` (cleanup of a released publication) only those no unreleased publication
        uses at the deletion itself — a representation a newer publication brought back keeps its entry."""

    def remove_document(self, document_id: str) -> None: ...

    def scoped(self, scope: Scope) -> ScopedLexical: ...


def _tsquery(terms: Sequence[str], prefix: bool = False) -> str:
    return " | ".join("'" + term.replace("'", "''").replace("\\", "") + "'" + (":*" if prefix else "")
                      for term in terms)


# --- memory --------------------------------------------------------------------------------------------------


class MemoryLexicalIndex:
    """SQLite FTS5 (`unicode61`) for words, phrases and prefixes; folded substrings in Python."""

    def __init__(self, db):
        self._db = db  # store.base.MemoryDatabase: memberships and representations are read from it
        self._lock = threading.RLock()
        self._sql = sqlite3.connect(":memory:", check_same_thread=False)
        self._sql.execute("CREATE VIRTUAL TABLE words USING fts5(k UNINDEXED, text, tokenize='unicode61')")
        self._sql.execute("CREATE TABLE scope(k TEXT PRIMARY KEY)")
        self._entries: dict[str, tuple[LexicalEntry, str, str, frozenset[str]]] = {}

    def add(self, entries: Sequence[LexicalEntry]) -> None:
        # In the shared memory transaction: a guarded write (`PublicationStore.write_guard`) and a deletion of the
        # document run one after the other, as in PostgreSQL.
        with self._db.transaction(), self._lock:
            for entry in entries:
                if entry.representation_id in self._entries:
                    continue
                self._entries[entry.representation_id] = (entry, fold(entry.text), skeleton(entry.text),
                                                          frozenset(identifiers(entry.text)))
                self._sql.execute("INSERT INTO words(k, text) VALUES (?, ?)", (entry.representation_id, entry.text))

    def count(self, representation_ids: Collection[str]) -> int:
        with self._lock:
            return sum(1 for key in set(representation_ids) if key in self._entries)

    def remove(self, representation_ids: Collection[str],
               unused: Callable[[Collection[str]], set[str]] | None = None) -> None:
        with self._db.transaction(), self._lock:
            for key in (unused(representation_ids) if unused is not None else representation_ids):
                if self._entries.pop(key, None) is not None:
                    self._sql.execute("DELETE FROM words WHERE k = ?", (key,))

    def remove_document(self, document_id: str) -> None:
        with self._db.transaction(), self._lock:
            self.remove([key for key, (entry, *_) in self._entries.items() if entry.document_id == document_id])

    def scoped(self, scope: Scope) -> "_MemoryScoped":
        from indexer.store.publication.memory import MEMBERSHIPS, REPRESENTATIONS

        with self._db.transaction():
            members = self._db.table(MEMBERSHIPS)
            items = self._db.table(REPRESENTATIONS)
            keys = sorted({rep_id for (pub_id, rep_id), member in members.items()
                           if pub_id in scope.publication_ids and rep_id in items
                           and allowed(scope, items[rep_id], member)})
        return _MemoryScoped(self, [key for key in keys if key in self._entries])


class _MemoryScoped:
    def __init__(self, index: MemoryLexicalIndex, keys: list[str]):
        self._index, self._keys = index, keys

    def run(self, kind: QueryKind, terms: Sequence[str], limit: int) -> list[tuple[str, str]]:
        index = self._index
        with index._lock:
            if kind == "substrings":
                wanted = [fold(term) for term in terms]
                scored = []
                for key in self._keys:
                    entry, folded, _, _ = index._entries[key]
                    hits = sum(folded.count(term) for term in wanted)
                    if hits:
                        scored.append((-hits, key, entry.text))
                return [(key, text) for _, key, text in sorted(scored)[:limit]]
            if kind == "words":
                match = " OR ".join('"' + term.replace('"', '') + '"' for term in terms)
            elif kind == "prefixes":
                match = " OR ".join('"' + term.replace('"', '') + '"*' for term in terms)
            else:
                match = " OR ".join('"' + term.replace('"', '') + '"' for term in terms)
            index._sql.execute("DELETE FROM scope")
            index._sql.executemany("INSERT INTO scope(k) VALUES (?)", [(key,) for key in self._keys])
            try:
                rows = index._sql.execute("""SELECT w.k, w.text FROM words w JOIN scope s ON s.k = w.k
                    WHERE words MATCH ? ORDER BY bm25(words), w.k LIMIT ?""", (match, limit)).fetchall()
            except sqlite3.OperationalError:
                rows = []
            return [(key, text) for key, text in rows]

    def members(self) -> list[str]:
        return list(self._keys)

    def scan(self, skeleton_value: str | None, identifier: str | None) -> list[str]:
        with self._index._lock:
            return [key for key in self._keys
                    if (skeleton_value is None or skeleton_value in self._index._entries[key][2])
                    and (identifier is None or identifier in self._index._entries[key][3])]


# --- PostgreSQL ----------------------------------------------------------------------------------------------


class PostgresLexicalIndex:
    """`{search}.lexical`: `tsvector` with the `simple` configuration for words, phrases and prefixes, the
    folded text for substrings (`strpos`), the skeleton and identifiers for exact-match scans."""

    def __init__(self, db):
        self._db = db  # store.db.Database

    def add(self, entries: Sequence[LexicalEntry]) -> None:
        with self._db.transaction() as conn:
            for entry in entries:
                self._db.run(conn, """INSERT INTO {search}.lexical (representation_id, document_id, text, folded,
                    skeleton, tsv, identifiers) VALUES (%s, %s, %s, %s, %s, to_tsvector('simple', %s), %s)
                    ON CONFLICT DO NOTHING""",
                             (entry.representation_id, entry.document_id, entry.text, fold(entry.text),
                              skeleton(entry.text), fold(entry.text), sorted(set(identifiers(entry.text)))))

    def count(self, representation_ids: Collection[str]) -> int:
        with self._db.transaction() as conn:
            return self._db.one(conn, "SELECT count(*) AS n FROM {search}.lexical WHERE representation_id = ANY(%s)",
                                (list(set(representation_ids)),))["n"]

    def remove(self, representation_ids: Collection[str],
               unused: Callable[[Collection[str]], set[str]] | None = None) -> None:
        with self._db.transaction() as conn:
            if unused is None:
                self._db.run(conn, "DELETE FROM {search}.lexical WHERE representation_id = ANY(%s)",
                             (list(representation_ids),))
                return
            # Checked in the deleting statement itself: an entry whose representation an unreleased publication
            # uses (brought back by a newer one) stays.
            self._db.run(conn, """DELETE FROM {search}.lexical l WHERE l.representation_id = ANY(%s)
                AND NOT EXISTS (SELECT 1 FROM {publication}.memberships m JOIN {publication}.manifests p
                    ON p.publication_id = m.publication_id
                    WHERE m.representation_id = l.representation_id AND p.status NOT IN ('aborted', 'retired'))""",
                         (list(representation_ids),))

    def remove_document(self, document_id: str) -> None:
        with self._db.transaction() as conn:
            self._db.run(conn, "DELETE FROM {search}.lexical WHERE document_id = %s", (document_id,))

    def scoped(self, scope: Scope) -> "_PostgresScoped":
        return _PostgresScoped(self._db, scope)


class _PostgresScoped:
    def __init__(self, db, scope: Scope):
        self._db, self._scope = db, scope

    def _where(self) -> tuple[str, list]:
        scope = self._scope
        conditions = ["m.publication_id = ANY(%s)"]
        params: list = [list(scope.publication_ids)]
        if not scope.include_excluded:
            conditions.append("NOT r.excluded_from_fact_search")
        if scope.kinds is not None:
            conditions.append("r.kind = ANY(%s)")
            params.append(list(scope.kinds))
        if scope.element_types is not None:
            conditions.append("r.element_type = ANY(%s)")
            params.append(list(scope.element_types))
        if scope.quality_statuses is not None:
            conditions.append("m.quality_status = ANY(%s)")
            params.append(list(scope.quality_statuses))
        if scope.section_element_ids is not None:
            conditions.append("(r.record->>'section_element_id') = ANY(%s)")
            params.append(list(scope.section_element_ids))
        if scope.page_range is not None:
            conditions.append("EXISTS (SELECT 1 FROM unnest(r.page_numbers) p WHERE p BETWEEN %s AND %s)")
            params += list(scope.page_range)
        return " AND ".join(conditions), params

    def _select(self, rank: str, match: str, match_params: list, limit: int | None) -> list[dict]:
        where, params = self._where()
        sql = f"""SELECT l.representation_id, l.text, {rank} AS rank FROM {{search}}.lexical l
            JOIN {{publication}}.memberships m ON m.representation_id = l.representation_id
            JOIN {{model}}.representations r ON r.representation_id = l.representation_id
            WHERE {where} AND ({match}) ORDER BY rank DESC, l.representation_id"""
        if limit is not None:
            sql += " LIMIT %s"
        rank_params = match_params if "%s" in rank else []
        with self._db.transaction() as conn:
            return self._db.all(conn, sql, [*rank_params, *params, *match_params,
                                            *([limit] if limit is not None else [])])

    def run(self, kind: QueryKind, terms: Sequence[str], limit: int) -> list[tuple[str, str]]:
        if not terms:
            return []
        if kind in ("words", "prefixes"):
            query = _tsquery([fold(term) for term in terms], prefix=kind == "prefixes")
            rows = self._select("ts_rank(l.tsv, to_tsquery('simple', %s))", "l.tsv @@ to_tsquery('simple', %s)",
                                [query], limit)
        elif kind == "phrases":
            phrases = [fold(term) for term in terms]
            match = " || ".join(["phraseto_tsquery('simple', %s)"] * len(phrases))
            rows = self._select(f"ts_rank(l.tsv, {match})", f"l.tsv @@ ({match})", phrases, limit)
        else:
            folded = [fold(term) for term in terms if term]
            count = " + ".join(["(length(l.folded) - length(replace(l.folded, %s, ''))) / length(%s)"] * len(folded))
            rank_params = [value for term in folded for value in (term, term)]
            where, params = self._where()
            match = " OR ".join(["strpos(l.folded, %s) > 0"] * len(folded))
            with self._db.transaction() as conn:
                rows = self._db.all(conn, f"""SELECT l.representation_id, l.text, ({count}) AS rank
                    FROM {{search}}.lexical l
                    JOIN {{publication}}.memberships m ON m.representation_id = l.representation_id
                    JOIN {{model}}.representations r ON r.representation_id = l.representation_id
                    WHERE {where} AND ({match}) ORDER BY rank DESC, l.representation_id LIMIT %s""",
                                    [*rank_params, *params, *folded, limit])
        return [(row["representation_id"], row["text"]) for row in rows]

    def members(self) -> list[str]:
        return [row["representation_id"] for row in self._select("0", "TRUE", [], None)]

    def scan(self, skeleton_value: str | None, identifier: str | None) -> list[str]:
        match, params = ["TRUE"], []
        if skeleton_value is not None:
            match.append("strpos(l.skeleton, %s) > 0")
            params.append(skeleton_value)
        if identifier is not None:
            match.append("%s = ANY(l.identifiers)")
            params.append(identifier)
        return [row["representation_id"] for row in self._select("0", " AND ".join(match), params, None)]
