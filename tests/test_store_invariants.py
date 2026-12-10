"""What the item store promises without saying so, checked on collections Hypothesis makes up.

Each test builds a small collection in the test database, states in plain Python what the
lists, counts and searches should hold, and compares. The rules come from past fixes (named at
each test) and from comments in app/database.py that say "must" or "the same as".
docs/reports/2026-12-09-fix-history-properties.md lists them with what was found.
"""
import json
from contextlib import closing

from hypothesis import given, settings
from hypothesis import strategies as st

from app import database as db
from app.vector import load_vec_extension
from tests.test_fix_history_properties import links_to, pages

# Every example builds a collection in the database: fewer of them than the pure rules get.
few = settings(max_examples=30)

CATEGORIES = ["文章", "影片", "工具", "筆記", "Inbox"]
URLS = ["https://example.com/a/{n}", "https://github.com/acme/tool-{n}", "https://www.youtube.com/watch?v=vid{n:08d}",
        "https://www.threads.net/@acme/post/p{n}", "note-{n}"]
# A few instants only, so that many items share one: the order of a list must not depend on luck.
STAMPS = ["2026-11-01T08:00:00+00:00", "2026-11-01T08:00:00+00:00", "2026-11-02T09:30:00+00:00", "2026-12-01T00:00:00+00:00"]
VOCABULARY = ["rust", "sqlite", "vector", "Whisper", "向量", "資料庫", "語音轉錄", "ai", "go", "c++", "100%", "a_b", "x~y"]

_words = st.lists(st.sampled_from(VOCABULARY), max_size=4).map(" ".join)
_item_specs = st.fixed_dictionaries({
    "origin": st.sampled_from(["manual", "radar", "telegram"]),
    "starred": st.booleans(), "read": st.booleans(), "archived": st.booleans(),
    "merged": st.sampled_from([False, False, False, True]),
    "swiped_up": st.sampled_from([False, False, True]),
    "category": st.sampled_from(CATEGORIES), "url": st.sampled_from(URLS),
    "stamp": st.sampled_from(STAMPS), "title": _words, "summary": _words,
    "tags": st.lists(st.sampled_from(VOCABULARY), max_size=2), "raw": _words,
})
_collections = st.lists(_item_specs, max_size=12)


def _fill(specs) -> dict:
    """Empty the item tables of this test's database and store `specs`; returns id -> spec."""
    stored = {}
    with closing(db.get_db_connection()) as conn, conn:
        for table in ("behavior_events", "item_citations", "items", "user_topic_weights"):
            conn.execute(f"DELETE FROM {table}")
    for n, spec in enumerate(specs):
        item_id = db.save_item({
            "url": spec["url"].format(n=n), "category_name": spec["category"], "origin": spec["origin"],
            "title_l1": spec["title"] or "未命名", "summary_l1": spec["summary"], "tech_tags": spec["tags"],
            "content_raw": spec["raw"], "is_starred": int(spec["starred"]), "is_read": int(spec["read"]),
        })
        stored[item_id] = spec
        with closing(db.get_db_connection()) as conn, conn:
            conn.execute("UPDATE items SET archived_at = ?, merged_into_id = ?, created_at = ?, updated_at = ? WHERE id = ?",
                         (spec["stamp"] if spec["archived"] else None, "someone" if spec["merged"] else "",
                          spec["stamp"], spec["stamp"], item_id))
            if spec["swiped_up"]:
                conn.execute("INSERT INTO behavior_events (event_type, item_id) VALUES ('swipe_up', ?)", (item_id,))
    return stored


def _ids(**filters) -> list:
    return [row["id"] for row in db.get_items(**filters, limit=-1, include_body=False)]


# The five views of the app and the request each one makes (frontend/src/stores/items.ts pageFilters).
VIEWS = {
    "inbox": dict(is_read=False, origin="curated"),
    "radar": dict(is_read=False, origin="radar"),
    "starred": dict(is_starred=True),
    "total": dict(),
    "archived": dict(archived="only"),
}


def _in_view(view: str, spec: dict) -> bool:
    """The rule in words: f423c1d (what the radar found stays in the radar until the owner
    keeps it), 99b0b04 (an archived card is in 封存 and nowhere else), merged cards are gone."""
    if spec["merged"]:
        return False
    if view == "archived":
        return spec["archived"]
    if spec["archived"]:
        return False
    kept = spec["starred"] or spec["swiped_up"]
    return {
        "inbox": not spec["read"] and (spec["origin"] != "radar" or kept),
        "radar": not spec["read"] and spec["origin"] == "radar" and not kept,
        "starred": spec["starred"],
        "total": True,
    }[view]


@few
@given(_collections)
def test_every_view_lists_what_its_count_says_and_what_the_rule_says(specs):
    stored = _fill(specs)
    counts = db.get_status_counts()
    for view, filters in VIEWS.items():
        listed = _ids(**filters)
        expected = {item_id for item_id, spec in stored.items() if _in_view(view, spec)}
        assert len(listed) == len(set(listed))
        assert set(listed) == expected, view
        assert db.count_items(**filters) == len(listed) == counts[view], view
    # Unread and in sight: the inbox or the radar, never both, never neither.
    assert not set(_ids(**VIEWS["inbox"])) & set(_ids(**VIEWS["radar"]))
    assert set(_ids(**VIEWS["inbox"])) | set(_ids(**VIEWS["radar"])) == set(_ids(is_read=False))


@few
@given(_collections)
def test_sidebar_numbers_are_the_number_of_cards_behind_them(specs):
    """99b0b04: the number beside a category counted archived cards the category did not list."""
    stored = _fill(specs)
    for category in db.get_all_categories():
        expected = sum(1 for spec in stored.values() if spec["category"] == category["name"] and _in_view("total", spec))
        assert category["item_count"] == db.count_items(category=category["name"]) == expected
    # Every card is one kind: the kind tabs split a list, they neither lose nor repeat a card.
    by_kind = [_ids(kind=kind) for kind in db.ITEM_KINDS]
    assert sorted(item_id for ids in by_kind for item_id in ids) == sorted(_ids())


@few
@given(_collections, st.integers(1, 5), st.sampled_from(db.ITEM_SORTS), st.sampled_from(sorted(VIEWS)))
def test_pages_put_end_to_end_are_the_whole_list(specs, size, sort, view):
    """Cards saved in the same instant keep one order across pages (the tie is broken by rowid)."""
    _fill(specs)
    whole = _ids(**VIEWS[view], sort=sort)
    paged, offset = [], 0
    while True:
        page = [row["id"] for row in db.get_items(**VIEWS[view], sort=sort, limit=size, offset=offset, include_body=False)]
        paged += page
        offset += size
        if len(page) < size:
            break
    assert paged == whole
    assert whole == list(reversed(_ids(**VIEWS[view], sort="oldest" if sort == "newest" else "newest")))


def _texts(spec: dict) -> list:
    return [spec["title"] or "未命名", spec["summary"], json.dumps(spec["tags"], ensure_ascii=False), "", spec["raw"]]


def _holds(spec: dict, word: str) -> bool:
    return any(word.lower() in text.lower() for text in _texts(spec))


@few
@given(_collections, st.lists(st.sampled_from(VOCABULARY), min_size=1, max_size=3, unique=True), st.integers(1, 4),
       st.sampled_from([dict(), dict(is_read=False, origin="curated"), dict(archived="include")]))
def test_a_search_finds_exactly_the_cards_holding_the_words(specs, words, size, filters):
    """6d56a5d: every word has to be found; only when no card holds them all does any word do.
    The count, the pages and the whole list tell the same story, for words of any length
    (three characters and up go through the index, shorter ones and symbols are scanned)."""
    stored = _fill(specs)
    in_scope = {item_id: spec for item_id, spec in stored.items()
                if not spec["merged"] and (filters.get("archived") == "include" or not spec["archived"])
                and (not filters.get("origin") or _in_view("inbox", {**spec, "archived": False}))}
    query = " ".join(words)
    found = _ids(query=query, **filters)
    every = {item_id for item_id, spec in in_scope.items() if all(_holds(spec, word) for word in words)}
    some = {item_id for item_id, spec in in_scope.items() if any(_holds(spec, word) for word in words)}
    assert len(found) == len(set(found))
    if every:
        assert set(found) == every
    elif some:
        assert set(found) == some
    assert db.count_items(query=query, **filters) == len(found)
    paged = [row["id"] for offset in range(0, len(found) + size, size)
             for row in db.get_items(query=query, **filters, limit=size, offset=offset, include_body=False)]
    assert paged == found


@few
@given(_collections, st.text(max_size=30))
def test_no_text_typed_into_the_search_box_breaks_the_search(specs, query):
    _fill(specs)
    found = _ids(query=query)
    assert db.count_items(query=query) == len(found) == len(set(found))
    assert len(db.search_candidates(query, limit=5)) <= 5


_operations = st.lists(st.one_of(
    st.tuples(st.just("save"), st.integers(0, 5), _words),
    st.tuples(st.just("retitle"), st.integers(0, 5), _words),
    st.tuples(st.just("star"), st.integers(0, 5), st.booleans()),
    st.tuples(st.just("archive"), st.integers(0, 5), st.booleans()),
    st.tuples(st.just("delete"), st.integers(0, 5), st.none()),
), max_size=14)


@few
@given(_operations)
def test_the_search_index_always_mirrors_the_items(operations):
    """b3918b2 (the index is rewritten only when text changes) and a246302 (a deleted card leaves
    nothing behind): after any run of saves, edits, stars, archives and deletes, the index holds
    the same cards with the same text."""
    _fill([])
    ids = {}
    for action, n, value in operations:
        if action == "save":
            ids[n] = db.save_item({"url": f"https://example.com/op/{n}", "title_l1": value or "未命名", "summary_l1": value,
                                   "tech_tags": value.split(), "content_raw": value})
        elif n in ids:
            if action == "retitle":
                db.update_item_field(ids[n], {"title_l1": value or "未命名", "tech_tags": value.split()})
            elif action == "star":
                db.update_item_field(ids[n], {"is_starred": int(value)})
            elif action == "archive":
                db.set_items_archived([ids[n]], value)
            elif action == "delete":
                assert db.delete_item(ids.pop(n))
    columns = "id, " + ", ".join(db.FTS_COLUMNS)
    with closing(db.get_db_connection()) as conn:
        items = [tuple(row) for row in conn.execute(f"SELECT {columns} FROM items ORDER BY id")]
        index = [tuple(row) for row in conn.execute(f"SELECT {columns} FROM items_fts ORDER BY id")]
    assert index == items
    assert sorted(row[0] for row in items) == sorted(ids.values())


@few
@given(st.integers(0, 2), st.sampled_from(["swipe_up", "swipe_down", "swipe_star", None]))
def test_a_deleted_card_is_named_nowhere_in_the_database(victim, swipe):
    """a246302: deleting an item left its vector (and before that, its links) behind."""
    _fill([])
    ids = [db.save_item({"url": f"https://example.com/del/{n}", "title_l1": f"card {n}", "tech_tags": ["rust"]}) for n in range(3)]
    db.save_citation({"source_parent_id": ids[0], "target_item_id": ids[1], "target_canonical_url": "https://example.com/del/1",
                      "target_name": "one", "mention_context": "mentions"})
    db.save_citation({"source_parent_id": ids[1], "target_item_id": ids[2], "target_canonical_url": "https://example.com/del/2",
                      "target_name": "two", "mention_context": "mentions"})
    db.update_item_field(ids[(victim + 1) % 3], {"merged_into_id": ids[victim]})
    if swipe:
        db.record_swipe(swipe, ids[victim])
    task = db.create_ingest_task(url="https://example.com/del/x", source="api")
    with closing(db.get_db_connection()) as conn, conn:
        conn.execute("UPDATE ingest_tasks SET item_id = ? WHERE id = ?", (ids[victim], task["id"]))

    assert db.delete_item(ids[victim])

    with closing(db.get_db_connection()) as conn:
        # Every table that can be read here: the vector table needs its extension, which
        # tests/test_vector_cleanup.py loads to check the same thing for vectors.
        has_vec = load_vec_extension(conn)
        tables = [row[0] for row in conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'")
                  if not row[0].startswith(("sqlite_", "items_fts_")) and (has_vec or "vec0" not in (row[1] or ""))
                  and not (row[0].startswith("vec_") and not has_vec)]
        for table in tables:
            for row in conn.execute(f'SELECT * FROM "{table}"'):
                for column, value in zip(row.keys(), tuple(row), strict=True):
                    assert ids[victim] not in str(value), f"{table}.{column} still names the deleted card"
    assert db.get_item_by_id(ids[victim]) is None
    assert len(_ids()) == 2 or len(_ids(archived="include")) == 2  # the others are still there


@few
@given(st.data(), pages())
def test_a_page_already_kept_is_found_under_any_of_its_links_and_never_overwritten(data, page):
    """b64e965 (a bookmark import overwrote the analysis of items already kept) and 5d8e523:
    "already kept" means the same page, by whatever link it was sent."""
    _fill([])
    stored_link, sent_link = data.draw(links_to(page)), data.draw(links_to(page))
    item_id = db.save_item({"url": stored_link, "title_l1": "讀過的分析", "deep_analysis": "## 重點", "content_raw": "原文"})
    before = db.get_item_by_id(item_id)

    assert db.save_item_if_new({"url": sent_link, "title_l1": "書籤標題", "deep_analysis": "", "content_raw": ""}) is None
    assert db.find_item_by_canonical_or_url(sent_link)["id"] == item_id
    assert db.find_item_by_same_page(sent_link)["id"] == item_id
    assert db.get_item_by_id(item_id) == before


def test_older_twitter_links_and_explicit_ports_are_the_same_page():
    _fill([])
    old = db.save_item({"url": "https://twitter.com/Foo/statuses/1888", "title_l1": "tweet"})
    port = db.save_item({"url": "https://example.com:443/Report/2026", "title_l1": "report"})
    city = db.save_item({"url": "https://ru.wikipedia.org/wiki/Москва", "title_l1": "city"})
    assert db.find_item_by_canonical_or_url("https://x.com/foo/status/1888?s=20")["id"] == old
    assert db.find_item_by_canonical_or_url("https://example.com/Report/2026?utm_source=mail")["id"] == port
    assert db.find_item_by_canonical_or_url("https://ru.wikipedia.org/wiki/Москва?utm_source=share")["id"] == city
    rust = db.save_item({"url": "https://en.wikipedia.org/wiki/Rust_(programming_language)", "title_l1": "language"})
    assert db.find_item_by_canonical_or_url("https://en.wikipedia.org/wiki/Rust_(video_game)") is None
    assert db.save_item_if_new({"url": "https://en.wikipedia.org/wiki/Rust_(video_game)", "title_l1": "game"}) not in (None, rust)


def test_a_repository_with_git_a_post_on_the_other_domain_and_a_note_are_found_again():
    """Found in review: each of these was stored, then not found under its other spelling."""
    _fill([])
    release = db.save_item({"url": "https://github.com/owner/repo.git/releases/tag/v1.0", "title_l1": "release"})
    post = db.save_item({"url": "https://www.threads.com/@a/post/1文", "title_l1": "post"})
    note = db.save_item({"url": "中文筆記/", "title_l1": "note"})
    assert db.find_item_by_same_page("https://github.com/owner/repo/releases/tag/v1.0")["id"] == release
    assert db.find_item_by_same_page("https://github.com/owner/repo.git/releases/tag/v1.0?utm_source=x")["id"] == release
    assert db.find_item_by_canonical_or_url("https://www.threads.net/@a/post/1文")["id"] == post
    assert db.save_item_if_new({"url": "https://www.threads.net/@a/post/1文", "title_l1": "again"}) is None
    assert db.find_item_by_canonical_or_url("中文筆記")["id"] == note


def test_a_host_or_a_name_outside_ascii_is_found_again_and_not_kept_twice():
    """Found in review: a host with no ASCII in it had no search key at all, and a name with a
    letter Python lower-cases and SQLite does not (dotted capital I) was looked for by other text."""
    _fill([])
    site = db.save_item({"url": "http://中文/", "title_l1": "site"})
    post = db.save_item({"url": "https://www.threads.com/@aaaaaaaaa\u0130/post/1文", "title_l1": "post"})
    repo = db.save_item({"url": "https://github.com/aaaaaaaaa\u0130/Repo.git", "title_l1": "repo"})
    for sent, kept in (("http://中文?utm_source=x", site), ("https://www.threads.net/@aaaaaaaaa\u0130/post/1文", post),
                       ("https://github.com/aaaaaaaaa\u0130/repo/issues/7", repo)):
        assert db.find_item_by_canonical_or_url(sent)["id"] == kept
        assert db.save_item_if_new({"url": sent, "title_l1": "again"}) is None
    assert db.find_item_by_same_page("http://中文?utm_source=x")["id"] == site


_tags = st.lists(st.sampled_from(["rust", " rust ", "AI", "ai", "向量", "", "  "]), max_size=4)
_tunes = st.lists(st.tuples(st.sampled_from(["rust", "AI", "向量", "other"]), st.sampled_from(["boost", "dampen", "mute", "reset"])), max_size=5)


def _weights() -> list:
    with closing(db.get_db_connection()) as conn:
        return [tuple(row) for row in conn.execute("SELECT * FROM user_topic_weights ORDER BY topic_tag")]


def _row(item_id: str) -> dict:
    with closing(db.get_db_connection()) as conn:
        return dict(conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone())


@few
@given(_tags, _tunes, st.sampled_from(db.SWIPE_LABEL_EVENTS), st.sampled_from(db.SWIPE_LABEL_EVENTS),
       st.sampled_from(["manual", "radar"]), st.booleans(), st.booleans())
def test_a_swipe_counts_once_and_undo_puts_everything_back(tags, tunes, swipe, again, origin, starred, read):
    """b380138: undo restores the item and the whole row of every topic weight it moved
    (a muted topic stays muted), and a second swipe on the same card is not a second vote."""
    _fill([])
    for tag, action in tunes:
        db.tune_topic_signal(tag, action)
    item_id = db.save_item({"url": "https://example.com/swipe", "title_l1": "card", "tech_tags": tags,
                            "origin": origin, "is_starred": int(starred), "is_read": int(read)})
    item_before, weights_before = _row(item_id), _weights()

    first = db.record_swipe(swipe, item_id)
    assert first["duplicate"] is False
    item_after, weights_after = _row(item_id), _weights()
    # Swiping is a triage status change, not new analysis: updated_at stays put.
    assert item_after["updated_at"] == item_before["updated_at"]
    second = db.record_swipe(again, item_id)
    assert second["duplicate"] is True and second["id"] == first["id"]
    assert (_row(item_id), _weights()) == (item_after, weights_after)

    assert db.undo_swipe_event(first["id"])["undone"] is True
    # Found here: undo stamped updated_at with the time of the undo, which put the card at the top
    # of its list and showed it to the radar digest as newly analysed.
    assert _row(item_id) == item_before
    assert _weights() == weights_before
    with closing(db.get_db_connection()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM behavior_events WHERE item_id = ?", (item_id,)).fetchone()[0] == 0
    assert db.undo_swipe_event(first["id"]) is None  # nothing left to undo
