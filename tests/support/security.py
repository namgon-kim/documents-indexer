"""Helpers for the pre-provision check paths of #61 (published content is assessed during ingestion)."""


def forget_assessments(world, document_id: str) -> None:
    """Content provided without a matching assessment record (published before its assessment covered it): every
    check of it goes through the query-time exception path. The document's security state stays as it is."""
    db = world.stores.db
    if hasattr(db, "table"):  # memory stores
        table = db.table("security.assessments")
        for key in [key for key, assessment in table.items() if assessment.document_id == document_id]:
            del table[key]
        return
    with db.transaction() as conn:
        db.run(conn, "DELETE FROM {security}.targets WHERE document_id = %s", (document_id,))


def checked_by_table(world, document_id: str, item, table) -> bool:
    """The item is checked by the table's check items, every one of them assessed during ingestion."""
    from indexer.security.elements import element_check_items

    expected = element_check_items(table)
    return bool(expected) and item.assess == expected and all(world.ingestion.security.assessed(document_id, expected))
