"""Local hybrid search may widen a miss. Strict list and citation searches stay separate."""
import csv
from contextlib import closing
from pathlib import Path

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


@pytest.mark.parametrize("query,decoy", [
    ("Mercury", "MercuryPlus"), ("cobalt", "cobaltite"), ("溫室氣體", "溫室氣體量測"),
    ("client.ts", "oldclient.tsx"), ("launch.json", "prelaunch.json.bak"), ("demo_v4.zip", "demo_v4.zip.old"),
    ("git rebase --abort", "git rebase --abort-old"), ("12.75", "112.750"), ("8088", "180889"),
    ("45192", "451920"), ("2023年5月1日", "2023年5月1日誌"), ("2022-12-31", "2022-12-310"),
    ("2026/09/13", "2026/09/130"),
])
async def test_complete_literal_beats_a_shorter_document(query, decoy):
    hit = _save(query, content_raw="補充資料與說明。" * 80)
    _save(decoy)
    results = await vector.search_hybrid(query, limit=30)
    assert results[0]["id"] == hit


@pytest.mark.parametrize("filename", ["server.ts", "index.html", "README.md", "report.csv"])
async def test_filename_survives_a_page_of_similar_names(filename):
    hit = _save(filename, content_raw="附件說明。" * 80)
    for i in range(6):
        _save(f"old{i}{filename}")
    assert (await vector.search_hybrid(filename, limit=5))[0]["id"] == hit


@pytest.fixture
def exact_targets():
    path = Path(__file__).resolve().parents[1] / "evals" / "search" / "exact.tsv"
    with path.open(encoding="utf-8-sig") as file:
        cases = list(csv.DictReader(file, delimiter="\t"))
    targets = {}
    for case in cases:
        q, title, decoy = case["query"], case["title"], case["decoy"]
        is_url = case["category"] == "url"
        targets[q] = _save(title, url=q if is_url else f"https://quotes.invalid/{title}", content_raw="補充說明。" * 80)
        _save(decoy, url=decoy if is_url else f"https://similar.invalid/{decoy}")
    return targets


async def test_exact_suite_with_similar_identifiers(exact_targets):
    for query, target in exact_targets.items():
        results = await vector.search_hybrid(query, limit=30)
        assert results and results[0]["id"] == target, query


async def test_url_only_hit_respects_archive_and_merge_filters():
    url = "https://archive.invalid/doc?id=19"
    hidden = _save("封存連結", url=url, archived_at="2026-12-01")
    merged = _save("合併連結", url=url + "2", merged_into_id=hidden)
    assert hidden not in {r["id"] for r in await vector.search_hybrid(url)}
    assert (await vector.search_hybrid(url, include_archived=True))[0]["id"] == hidden
    assert merged not in {r["id"] for r in await vector.search_hybrid(url + "2", include_archived=True)}


def test_literal_ties_keep_main_fusion_order_before_supplements(monkeypatch):
    first = _save("發行說明", content_raw="下載 build.zip 後解壓縮")
    second = _save("使用 build.zip")
    partial = _save("build.zip.bak")
    extra = _save("other")
    fts = [{"id": value} for value in (partial, second, first)]
    neighbours = [{"item_id": value, "similarity": 0.9} for value in (partial, extra, first)]
    monkeypatch.setattr(vector, "search_similar_items", lambda *args, **kwargs: neighbours)
    baseline = vector._merge_hybrid_results(fts, [1.0], model="semantic")
    results = vector._merge_hybrid_results(fts, [1.0], model=vector.LOCAL_EMBEDDING_MODEL, query="build.zip")
    exact_order = [r["id"] for r in baseline if r["id"] in {first, second}]
    assert exact_order == [first, second]
    assert [r["id"] for r in results] == [*exact_order, partial, extra]
