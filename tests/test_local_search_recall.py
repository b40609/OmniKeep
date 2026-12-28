"""Local hybrid search may widen a miss. Strict list and citation searches stay separate."""
from contextlib import closing

import pytest

from app import database as db, vector
from app.search_recall import _one_edit, related_terms


@pytest.fixture(autouse=True)
def _database():
    db.init_db()
    vector.init_vector_db()


def _save(title, **extra):
    return db.save_item({"url": f"https://recall.invalid/{title}", "title_l1": title, **extra})


@pytest.mark.parametrize("typed,actual", [
    ("contianer", "container"), ("cotainer", "container"),
    ("containeer", "container"), ("contaimer", "container"),
])
async def test_one_edit_beats_a_partial_match(typed, actual):
    wanted = _save("Deployment", content_raw=f"portable {actual} images")
    _save("portable radios")
    results = await vector.search_hybrid(f"portable {typed}", limit=1)
    assert [row["id"] for row in results] == [wanted]


def test_near_spellings_are_bounded_and_checked():
    assert not _one_edit("commit", "commit")
    assert not _one_edit("commit", "common")
    assert not _one_edit("commit", "committed")
    with closing(db.get_db_connection()) as conn:
        cursor = conn.cursor()
        assert not related_terms(cursor, ["x" * 129], True)
        assert not related_terms(cursor, ["OR", "a_b", "%", 'a"b', "NOT"], True)
        assert not related_terms(cursor, ["containre"], False)


async def test_literal_beats_synonym_and_hash_collision():
    hit = _save("捷運")
    other = _save("地鐵路線")
    assert vector.store_item_embedding(other, vector.local_embedding("捷運", vector.DEFAULT_DIM),
                                       vector.LOCAL_EMBEDDING_MODEL)
    results = await vector.search_hybrid("捷運")
    assert results[0]["id"] == hit
    assert results[1]["id"] == other and results[1]["fts_rank"] is None
    assert results[0]["rrf_score"] > results[1]["rrf_score"]


async def test_aliases_respect_archive_merge_and_citation_scope():
    hit = _save("地鐵轉乘")
    archived = _save("地下鐵", archived_at="2026-12-01", summary_l1="地鐵")
    _save("地鐵時刻表", merged_into_id=hit)
    assert db.get_items(query="捷運") == []
    assert db.search_candidates("捷運") == []
    assert not await vector.search_hybrid("捷運", usable_only=True)
    assert [r["id"] for r in await vector.search_hybrid("捷運")] == [hit]
    assert {r["id"] for r in await vector.search_hybrid("捷運", include_archived=True)} == {hit, archived}


async def test_scattered_characters_need_multiple_clues():
    hit = _save("海邊散步", content_raw="沿岸發現彩色玻璃")
    _save("海報製作")
    assert [r["id"] for r in await vector.search_hybrid("海岸拾彩玻")] == [hit]
    assert not await vector.search_hybrid("海海海海")


def test_missing_fts_still_supports_local_aliases():
    hit = _save("捷運")
    with closing(db.get_db_connection()) as conn, conn:
        conn.execute("DROP TABLE items_fts")
    assert [r["id"] for r in db.search_candidates("subway", local_recall=True)] == [hit]
