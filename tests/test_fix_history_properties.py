"""Bugs this project has fixed, each stated as a rule that must hold for every input.

A fix usually came with a test of the one input that was reported. Here the rule behind the fix
is checked against inputs Hypothesis makes up, which is how the neighbours of a fixed bug are
found (a link with brackets, a port, another script). Each test names the fix commits it comes
from; docs/reports/2026-12-09-fix-history-properties.md lists every fix commit and where its
rule is checked.
"""
import importlib.util
import ipaddress
import itertools
import json
import math
import re
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
from bs4 import BeautifulSoup
from hypothesis import assume, example, given
from hypothesis import strategies as st

from app import ai_status, database, error_translate, network, snapshot, url_canon, vector, zh_text
from app.parsers import transcript
from app.providers.openai_compatible import json_part
from app.radar import scheduler as radar
from app.url_canon import canonical_url, search_key

ROOT = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("upgrade_ytdlp_properties", ROOT / "scripts" / "upgrade_ytdlp.py")
upgrade_ytdlp = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = upgrade_ytdlp
_spec.loader.exec_module(upgrade_ytdlp)


# ── Links: the same page is found once, different pages stay apart ──
# 5d8e523 (different YouTube videos taken for one), e7ab107 (a repository's new release taken
# for the repository), 1c47c5c / dc7852a neighbours found here: brackets, ports, IPv6, /statuses/.

_LOWER = "abcdefghijklmnopqrstuvwxyz"
_label = st.text(alphabet=_LOWER + "0123456789", min_size=1, max_size=8)
_hosts = st.one_of(
    st.sampled_from(["example.com", "news.example.org", "blog.example.co.uk", "zh.wikipedia.org"]),
    st.builds(lambda a, b: f"{a}.{b}.dev", _label, _label),
)
# What turns up in real paths: letters in both cases, digits, punctuation that needs no escape,
# brackets (Wikipedia), and letters outside ASCII (SQLite's lower() leaves those as they are).
_word = st.text(alphabet=_LOWER + "ABCXYZ0123456789-_.~@:+,;=ÄäМм文", min_size=1, max_size=10)
_segment = st.one_of(_word, st.builds("{}_({})".format, _word, _word))  # a bracket a link opens, it closes
_paths = st.lists(_segment, max_size=4).map(lambda parts: "".join("/" + part for part in parts))
_KEPT_KEYS = ["id", "p", "page", "q", "v", "t", "list", "tab", "lang"]
_values = st.text(alphabet=_LOWER + "ABC0123456789-_.", max_size=8)
_kept_params = st.lists(st.tuples(st.sampled_from(_KEPT_KEYS), _values), max_size=3)
_tracking_keys = st.one_of(
    st.sampled_from(sorted(url_canon.TRACKING_PARAMS)),
    st.builds(lambda prefix, rest: prefix + rest, st.sampled_from(url_canon.TRACKING_PREFIXES), _label),
)
_tracking_params = st.lists(st.tuples(_tracking_keys, _values), max_size=3)


def _query(pairs) -> str:
    return "&".join(f"{key}={value}" for key, value in pairs)


@st.composite
def pages(draw):
    """A web page: (host, path, the parameters that tell pages apart)."""
    return draw(_hosts), draw(_paths), draw(_kept_params)


def _plain(page) -> str:
    host, path, params = page
    return f"https://{host}{path}" + (f"?{_query(params)}" if params else "")


@st.composite
def links_to(draw, page):
    """Another way the same page is linked: letter case of scheme and host, the default port
    spelled out, a trailing slash, share-button parameters mixed in anywhere, a fragment."""
    host, path, params = page
    scheme = draw(st.sampled_from(["https", "HTTPS", "Https"]))
    host = draw(st.sampled_from([host, host.upper(), host.capitalize()]))
    port = draw(st.sampled_from(["", ":443"]))
    slash = draw(st.sampled_from(["", "/"]))
    query = draw(st.permutations(list(params) + draw(_tracking_params)))
    fragment = draw(st.sampled_from(["", "#top", "#:~:text=x"]))
    return f"{scheme}://{host}{port}{path}{slash}" + (f"?{_query(query)}" if query else "") + fragment


@given(st.data(), pages())
def test_every_link_to_a_page_has_one_canonical_form(data, page):
    assert canonical_url(data.draw(links_to(page))) == canonical_url(_plain(page))


@given(pages(), pages())
def test_different_pages_never_share_a_canonical_form(one, other):
    """A link is told apart by its host, its path and its own parameters, whatever characters
    they hold. (Trailing slashes and a .git ending are the two things a path may lose.)"""
    def identity(page):
        host, path, params = page
        return host, re.sub(r"(/|\.git)+$", "", path), sorted(parse_qsl(_query(params), keep_blank_values=True))

    assume(identity(one) != identity(other))
    assert canonical_url(_plain(one)) != canonical_url(_plain(other))


@pytest.mark.parametrize("one, other", [
    ("https://en.wikipedia.org/wiki/Rust_(programming_language)", "https://en.wikipedia.org/wiki/Rust_(video_game)"),
    ("https://learn.microsoft.com/dotnet/api/system.string.format(v=net-8.0)", "https://learn.microsoft.com/dotnet/api/system.string.format(v=net-9.0)"),
])
def test_pages_with_brackets_in_the_address_stay_apart(one, other):
    assert canonical_url(one) == one
    assert canonical_url(one) != canonical_url(other)


@pytest.mark.parametrize("text, link", [
    ("see https://cursor.com/docs (tool)", "https://cursor.com/docs"),
    ("(https://example.com/a)", "https://example.com/a"),
    ("讀這篇（https://example.com/wiki/A_(b)）", "https://example.com/wiki/A_(b)"),
    ('<a href="https://example.com/a">', "https://example.com/a"),
    ("https://example.com/a)", "https://example.com/a"),
    ("https://example.com/a)說明", "https://example.com/a"),
    ("https://example.com/a。", "https://example.com/a"),
    ("https://example.com/a，這篇不錯", "https://example.com/a"),
    ("看 https://example.com/a，這篇不錯", "https://example.com/a"),
    ("see HTTPS://Example.com/a.", "https://example.com/a"),
])
def test_a_link_inside_a_sentence_loses_the_sentence_not_its_own_brackets(text, link):
    assert canonical_url(text) == link


_SENTENCES = ["{}", "see {} now", "({})", "[{}]", "讀這篇（{}）", "{}，這篇不錯", "{}。", "看 {}", "「{}」", "{}, and more.",
              '<a href="{}">', "First: {}; second: later!", "{})", "{}）說明"]


@given(pages(), st.sampled_from(_SENTENCES), st.sampled_from(["https", "HTTPS", "Https", "http", "HTTP"]))
def test_a_link_is_the_same_link_inside_any_sentence(page, sentence, scheme):
    """Found here and in review: `HTTPS://` inside a sentence was not seen as a link, and a link
    with nothing before it kept the bracket or the Chinese that came after it."""
    host, path, params = page
    assume(not path.endswith(tuple(".,;:!?'")) and not params)  # a sentence's own full stop is not told apart
    link = f"{scheme}://{host}{path}"
    assert canonical_url(sentence.format(link)) == canonical_url(link)


@given(st.integers(0, 2**128 - 1).map(ipaddress.IPv6Address), st.sampled_from([None, 80, 443, 8080]), st.sampled_from(["", "/x"]))
def test_an_ipv6_link_is_still_a_link_to_that_address(address, port, path):
    """Found here: the brackets were dropped, and what was left could not be opened or read again."""
    canon = canonical_url(f"http://[{address}]" + (f":{port}" if port else "") + path)
    assert ipaddress.ip_address(urlsplit(canon).hostname) == address
    assert urlsplit(canon).port == (port if port == 8080 else None)


@pytest.mark.parametrize("note", [
    "http://<host>/api/v1\nthe-second-line-of-the-note",
    'http://"quoted"/x',
    "h\nttp://example.com/a",
    "http\u017f://example.com/a 這種寫法",
])
def test_text_that_only_looks_like_a_link_is_kept_as_the_note_it_is(note):
    """Found in review: Python reads more as a link than a link is (it takes line breaks out, and
    `s` matched the long s when case was ignored). What came out was not what was typed, changed
    when read again, and was looked for by pieces the stored text does not have."""
    assert canonical_url(note) == note
    assert search_key(note) and search_key(note) in _sqlite_lower(note)


@given(st.one_of(st.text(max_size=40), st.builds("{}{}/".format, st.sampled_from(["http://", "//", "HTTPS://"]), st.text(max_size=20))))
def test_the_host_of_a_link_is_the_one_python_reads_but_for_letters_outside_ascii(text):
    """canonical_url reads the host itself, to leave letters outside ASCII as typed."""
    try:
        parts = urlsplit(text)
    except ValueError:
        return
    assert url_canon._host(parts).lower() == (parts.hostname or "").lower()
    assert url_canon._host(parts) == _sqlite_lower(url_canon._host(parts))


@given(st.one_of(pages().map(_plain), st.text(max_size=60)))
@example("(HTTP://(u@Example.com/a/b)")
@example("http://user@example.com/a)")
@example("Https://\u3000/")
@example("http://<;B@www.Y9Z>/\xc4")
@example("https://example.com/a/.git")
@example("https://github.com/owner/.git")
@example("https://github.com/owner/repo.git.git")
@example("https://github.com/owner/.git.git")
@example("https://github.com/owner/repo.GIT.git/releases/tag/v1")
@example("https://example.com/a)說明")
@example("a /")
@example("http://[::1]:8080/x")
def test_canonical_form_is_stable(text):
    """Canonical forms are stored (citations) and compared: canonicalising one again must not move it."""
    for repo_level in (True, False):
        once = canonical_url(text, repo_level=repo_level)
        assert canonical_url(once, repo_level=repo_level) == once


@given(pages(), _tracking_params)
def test_tracking_parameters_go_and_every_other_parameter_stays(page, tracking):
    host, path, params = page
    canon = canonical_url(f"https://{host}{path}?{_query(tracking + params)}")
    kept = parse_qsl(urlsplit(canon).query, keep_blank_values=True)
    assert sorted(kept) == sorted(parse_qsl(_query(params), keep_blank_values=True))


_video_ids = st.text(alphabet=_LOWER + _LOWER.upper() + "0123456789_-", min_size=11, max_size=11)


@given(_video_ids, _video_ids, st.data())
def test_youtube_links_are_told_apart_by_video_and_by_nothing_else(video, other, data):
    forms = ["https://www.youtube.com/watch?v={}", "https://youtu.be/{}", "https://m.youtube.com/shorts/{}",
             "https://www.youtube.com/embed/{}", "https://music.youtube.com/watch?si=abc&v={}&t=42",
             "https://www.youtube.com/live/{}?feature=share", "https://youtu.be/{}?si=x&t=1"]
    first, second = data.draw(st.sampled_from(forms)), data.draw(st.sampled_from(forms))
    assert canonical_url(first.format(video)) == canonical_url(second.format(video))
    assert (canonical_url(first.format(video)) == canonical_url(second.format(other))) == (video == other)


@given(_label, _label, st.sampled_from(["", "/releases/tag/v1.2", "/issues/7", "/blob/main/README.md", "/tree/Dev"]))
def test_a_repository_page_folds_into_the_repository_only_when_asked(owner, repo, page):
    assume(not repo.endswith("git"))
    link = f"https://GitHub.com/{owner.capitalize()}/{repo}{page}"
    assert canonical_url(link) == f"https://github.com/{owner}/{repo}"
    # The radar compares pages: a new release is news, the repository is not.
    assert (canonical_url(link, repo_level=False) == f"https://github.com/{owner}/{repo}") == (page == "")


def _sqlite_lower(text: str) -> str:
    """lower() as SQLite does it: ASCII letters only."""
    return "".join(ch.lower() if ch.isascii() else ch for ch in text)


_x_links = st.builds(
    lambda host, user, word, post: f"https://{host}/{user}/{word}/{post}",
    st.sampled_from(["x.com", "twitter.com", "mobile.twitter.com", "www.twitter.com"]),
    _label.map(str.capitalize), st.sampled_from(["status", "statuses"]), st.integers(1, 10**19).map(str))


@given(st.data(), st.one_of(pages().flatmap(links_to), _x_links,
                            _video_ids.map("https://youtu.be/{}?si=a".format),
                            st.builds("https://www.threads.com/@{}/post/{}".format, _label.map(str.upper), _label.map(str.capitalize))))
def test_search_key_is_inside_every_link_with_the_same_canonical_form(data, stored):
    """find_item_by_canonical_or_url narrows the table with `lower(url) LIKE %key%` before it
    compares canonical forms: a stored link the key is not in is never found again."""
    for repo_level in (True, False):
        key = search_key(canonical_url(stored, repo_level=repo_level))
        assert key and key in _sqlite_lower(stored)


_repo_pages = st.builds(
    "https://{}/{}/{}{}{}".format, st.sampled_from(["github.com", "www.github.com", "GitHub.com:443"]),
    _label.map(str.capitalize), _label.map(str.upper), st.sampled_from(["", ".git", ".GIT", ".git.git"]),
    st.sampled_from(["", "/", "/releases/tag/V1.0", "/blob/main/文件.md", "/tree/Dev/"]))
_thread_posts = st.builds(
    "https://{}/@{}/post/{}{}".format, st.sampled_from(["www.threads.com", "threads.net", "www.threads.net", "Threads.com"]),
    _label.map(str.capitalize), st.text(alphabet=_LOWER + "ABC0123456789_-文Ä", min_size=1, max_size=8),
    st.sampled_from(["", "?igshid=x", "/"]))
_notes = st.text(alphabet=_LOWER + "ABC 文筆記Мм/#.", min_size=1, max_size=12)


# Letters that str.lower() moves and SQLite's lower() does not (Kelvin sign, dotted I, dotless i,
# long s, Ä, М), next to letters both leave alone.
_odd_word = st.text(alphabet="abAZ09\u212a\u0130\u0131\u017fÄМм中文", min_size=1, max_size=10)
_odd_links = st.one_of(
    st.builds("{}://{}{}".format, st.sampled_from(["http", "HTTPS"]), _odd_word,
              st.sampled_from(["", "/", "?utm_source=x", ":443/a", "/A/b.git"])),
    st.builds("https://GitHub.com/{}/{}{}".format, _odd_word, _odd_word, st.sampled_from(["", ".git", "/releases/tag/V1"])),
    st.builds("https://www.threads.com/@{}/post/{}".format, _odd_word, _odd_word),
    st.builds("https://twitter.com/{}/status/{}".format, _odd_word, st.integers(1, 10**19)),
)


@given(st.one_of(_repo_pages, _thread_posts, _notes, _odd_links, st.text(max_size=40)))
@example("https://github.com/owner/repo.git/releases/tag/v1.0")
@example("https://www.threads.com/@a/post/1文")
@example("中文筆記/")
@example("http://中文/")
@example("https://台灣.台灣/")
@example("http://\u212a")
@example("http://\u0130")
@example("https://github.com/aaaaaaaaa\u0130/repo")
@example("https://www.threads.com/@aaaaaaaaa\u0130/post/1文")
@example("https://www.:443/a")
@example("http://\x01/")
@example("http://<host>/api/v1\nthe-second-line-of-the-note")
def test_whatever_is_stored_holds_its_own_search_key(stored):
    """Found in review: a repository stored with .git, a Threads post on the other domain and a
    note with no ASCII in it were never found again, and the second two were kept twice. Then a
    host with no ASCII in it (http://中文/) had nothing to be looked for by, and a name with a
    letter Python lower-cases and SQLite does not was looked for by text that was not stored."""
    for repo_level in (True, False):
        canon = canonical_url(stored, repo_level=repo_level)
        key = search_key(canon)
        assert key in _sqlite_lower(stored)
        assert key or not re.search(r"[^\x00-\x20\x7f]", canon)  # something to look for, if anything is there


# ── Search words (343e0bc, 6d56a5d, 4b8283a) ─────────────────────

_query_text = st.text(alphabet=st.one_of(
    st.sampled_from(list("abcXYZ019 \t\n\"'%_~*-+().#:^") + ["語", "音", "轉", "錄", "有", "關", "的", "嗎", "哪", "些", "和", "\x00"]),
    st.characters(codec="utf-8")), max_size=80)


@given(_query_text)
def test_search_words_are_the_distinct_words_typed_and_safe_inside_an_fts_string(query):
    words = database.search_words(query)
    assert len(words) <= database.SEARCH_MAX_WORDS
    assert len({word.lower() for word in words}) == len(words)
    for word in words:
        assert word and word in query
        assert '"' not in word and "\x00" not in word and not any(ch.isspace() for ch in word)
    if not words:
        assert not query.replace('"', " ").replace("\x00", " ").split()


@given(_query_text, st.booleans())
def test_sentence_terms_come_from_the_query_and_stay_few(query, loose):
    words = database.search_words(query)
    terms = database.expand_search_words(words, loose)
    assert len(terms) <= database.SEARCH_MAX_WORDS
    assert len({term.lower() for term in terms}) == len(terms)
    for term in terms:
        assert term and any(term in word for word in words)  # a term can only find what was typed


@given(st.text(alphabet="語音轉錄辨識合成向量資料庫排程器", min_size=2, max_size=6),
       st.sampled_from(["我收藏過哪些跟{}有關的內容", "有沒有{}的文章", "{}是什麼", "請問{}怎麼用"]))
def test_a_term_inside_a_chinese_question_is_searched_as_a_term(term, question):
    """343e0bc: the whole question used to be searched as one word, which no item contains."""
    assume(not database._CJK_STOP.search(term) and not database._CJK_CONNECTIVES.search(term))
    words = database.search_words(question.format(term))
    assert term in database.expand_search_words(words)


@given(st.text(alphabet="ab%_~x", min_size=1, max_size=6), st.text(alphabet="ab%_~xy ", max_size=12))
def test_like_pattern_finds_the_word_as_written(word, text):
    """% and _ typed into the search box are characters, not wildcards."""
    import sqlite3
    with sqlite3.connect(":memory:") as conn:
        found = conn.execute("SELECT ? LIKE ? ESCAPE '~'", (text, database._like_pattern(word))).fetchone()[0]
    assert bool(found) == (word.lower() in text.lower())


# ── A model's answer still holds the object it was asked for (b358eb2, bd12db1, f3195f0) ──

def _pieces(tokens, max_size=14):
    """Text made of these pieces and of any other characters."""
    return st.lists(st.one_of(st.sampled_from(tokens), st.characters(codec="utf-8", exclude_categories=["Cs"])),
                    max_size=max_size).map("".join)


_json_text = _pieces(list("abc {}[]\"'\\\n\t:,`") + ["```arch\n", "```", "<think>", "</think>", "中", "文"])
_objects = st.dictionaries(st.text(alphabet=_LOWER + "_", min_size=1, max_size=8),
                           st.one_of(_json_text, st.integers(-5, 5), st.lists(_json_text, max_size=3)),
                           min_size=1, max_size=4)
_WRAPPERS = ["{}", "```json\n{}\n```", "```\n{}\n```", "<think>\nlet me {{think}} about ```json\n</think>\n{}",
             "Here is the JSON you asked for:\n{}", "{}\n\nLet me know if you need anything else.",
             "<think>plan</think>\n```json\n{}\n```\n", "好的，以下是分析結果：\n```json\n{}\n```",
             "```json\n{}\n```\nThe fence above holds the answer.",
             '\ufeff<think>draft {"draft": 1}</think>\n{}', 'Sure!\n<think>draft {"draft": 1}</think>\n{}',
             '\ufeff{}', "{}\n<think>was that right? {yes}</think>", "{}\nNote: that is all of it, as asked."]


@given(_objects, st.sampled_from(_WRAPPERS), st.booleans())
def test_the_object_in_a_models_answer_is_read_back_whole(obj, wrapper, pretty):
    """Fences, a thinking block and a sentence around the object are dropped; nothing inside its
    strings is (an analysis carries ```arch blocks, and may quote <think> tags or braces)."""
    answer = wrapper.replace("{}", json.dumps(obj, ensure_ascii=False, indent=2 if pretty else None))
    assert json.loads(json_part(answer), strict=False) == obj


@given(_objects, st.sampled_from(_WRAPPERS[:6]), st.data())
def test_an_answer_cut_short_is_refused_not_read_as_something_inside_it(obj, wrapper, data):
    """Found in review: when the object was cut off (the length limit) or broken, an object inside
    it was handed back as the answer, so a failed analysis passed for a finished one."""
    whole = json.dumps(obj, ensure_ascii=False)
    cut = whole[:data.draw(st.integers(1, len(whole) - 1))]
    with pytest.raises(ValueError):
        json.loads(json_part(wrapper.replace("{}", cut)), strict=False)


@pytest.mark.parametrize("answer", [
    '{"title_l1": "T", "sub_entities": [{"name": "toolA"}], "deep_analysis": "cut',
    '{"title_l1": "T", "deep_analysis": "config: {"host": "x"}", "summary_l1": "ok"}',
    '<think>first draft {"a": 1} then I realized {"b": 2}...',
    'Example {"example": true}.\nResult:\n{"real": true}',
    '[{"id": 1}, {"id": 2}]',
    '{"id": 1}\n{"id": 2}',
    '{"category": "工具", "summary_l1": "摘要"}, "tech_tags": ["AI"], "deep_analysis": "## 深度分析"}',
    '{"impact": 5, "confidence": 0.9}}, "relevant": false}',
    '{"ok": true}} extra',
    '{"a": 1}]',
])
def test_an_answer_that_is_not_one_object_is_refused(answer):
    with pytest.raises(ValueError):
        json.loads(json_part(answer), strict=False)


_LEFTOVERS = ["}", "]", "}}", "} extra", '"', ', "k": 1}', ": 1}", "\n}\n", " ]", ",", ' "k"']


@given(_objects.filter(lambda obj: "<think>" not in json.dumps(obj)),
       st.one_of(st.sampled_from(_LEFTOVERS), _objects.map(lambda more: ", " + json.dumps(more, ensure_ascii=False)[1:])),
       st.sampled_from(["{}", "```json\n{}\n```", "<think>plan</think>\n{}", "{}\n\nLet me know if you need anything else."]))
def test_an_object_closed_too_early_is_refused_not_read_as_its_first_half(obj, leftover, wrapper):
    """Found in review: `{"a": 1}, "b": 2}` was read as {"a": 1}. The stray brace ended the object
    and the fields after it went without a word: an analysis lost its second half, and a verdict
    its `"relevant": false`."""
    answer = wrapper.replace("{}", json.dumps(obj, ensure_ascii=False) + leftover)
    with pytest.raises(ValueError):
        json.loads(json_part(answer), strict=False)


@pytest.mark.parametrize("answer, obj", [
    ('Here: {"a": 1, <think>hmm</think> "b": 2}', {"a": 1, "b": 2}),
    ('{"a": 1, <think>one {more} thought</think> "b": 2}', {"a": 1, "b": 2}),
    ('{"a": 1}\n<think>was that right? {yes}</think>', {"a": 1}),
    ('Sure!\n<think>draft {"draft": 1}</think>\n{"real": 2}', {"real": 2}),
    ('\ufeff<think>draft {"draft": 1}</think>\n{"real": 2}', {"real": 2}),
])
def test_thinking_anywhere_outside_the_strings_is_still_dropped(answer, obj):
    """What this read before it looked closer at <think> blocks, it reads the same now."""
    assert json.loads(json_part(answer), strict=False) == obj


@given(_objects)
def test_a_line_break_typed_raw_inside_a_string_is_accepted(obj):
    """b358eb2: models write real line breaks inside JSON strings."""
    marks = {"\n": "\ue000", "\t": "\ue001"}  # stand-ins that json.dumps leaves alone
    assume(not any(mark in json.dumps(obj, ensure_ascii=False) for mark in marks.values()))

    def held(value):
        if isinstance(value, str):
            return value.replace("\n", marks["\n"]).replace("\t", marks["\t"])
        return [held(part) for part in value] if isinstance(value, list) else value

    raw = json.dumps({key: held(value) for key, value in obj.items()}, ensure_ascii=False)
    raw = raw.replace(marks["\n"], "\n").replace(marks["\t"], "\t")
    assert json.loads(json_part(raw), strict=False) == obj


# ── Vector similarity is a cosine (a19d302) ──────────────────────

_floats = st.floats(-100, 100, allow_nan=False, width=32)
_vectors = st.integers(2, 12).flatmap(lambda n: st.tuples(st.lists(_floats, min_size=n, max_size=n),
                                                       st.lists(_floats, min_size=n, max_size=n)))


@given(_vectors, st.floats(0.01, 50))
def test_cosine_similarity_is_a_cosine(pair, scale):
    a, b = pair
    sim = vector.cosine_similarity(a, b)
    assert -1.0 <= sim <= 1.0
    assert sim == pytest.approx(vector.cosine_similarity(b, a), abs=1e-6)
    norm_a, norm_b = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(x * x for x in b))
    assume(norm_a > 1e-3 and norm_b > 1e-3)
    assert sim == pytest.approx(sum(x * y for x, y in zip(a, b, strict=True)) / (norm_a * norm_b), abs=1e-3)
    assert vector.cosine_similarity(a, a) == pytest.approx(1.0, abs=1e-4)
    # Length says nothing about direction: the L2 distance this replaced grew with it.
    assert vector.cosine_similarity([x * scale for x in a], b) == pytest.approx(sim, abs=1e-3)


# ── Version numbers compare by value (8d947c7) ───────────────────

_version = st.lists(st.integers(0, 2030), min_size=2, max_size=4)


def _written(numbers, pads) -> str:
    return ".".join(str(number).zfill(pad) for number, pad in zip(numbers, pads, strict=False))


@given(_version, _version, st.lists(st.integers(1, 4), min_size=4, max_size=4), st.lists(st.integers(1, 4), min_size=4, max_size=4))
def test_versions_are_equal_exactly_when_their_numbers_are(one, other, pads, other_pads):
    """2026.12.06 (PyPI) and 2026.12.6 (pip) are one release: comparing the text upgraded every hour."""
    same = upgrade_ytdlp.normalize_version(_written(one, pads)) == upgrade_ytdlp.normalize_version(_written(other, other_pads))
    assert same == (one == other)
    latest = {"yt-dlp": _written(one, pads), "yt-dlp-ejs": ""}
    assert upgrade_ytdlp.outdated(latest, {"yt-dlp": _written(other, other_pads), "yt-dlp-ejs": ""}) == (one != other)


# ── Subtitles: Chinese is not written one character per space (5ff2bb9) ──

_cjk_token = st.text(alphabet="已經把戰術講完這是測試", min_size=1, max_size=3)
_LATIN = ["AI", "GPT", "Whisper", "2026", "RAG"]
_latin_token = st.sampled_from(_LATIN)


@given(st.lists(st.one_of(_cjk_token, _latin_token), min_size=1, max_size=12))
def test_auto_caption_tokens_join_without_spaces_between_chinese_characters(tokens):
    """YouTube's speech recognition writes every token with a leading space."""
    segs = [{"utf8": token if n == 0 else " " + token} for n, token in enumerate(tokens)]
    text = transcript._json3_event_text(segs)
    assert not re.search(r"[一-鿿] +[一-鿿]", text)
    assert text.replace(" ", "") == "".join(tokens)  # only spaces are dropped
    for left, right in itertools.pairwise(tokens):  # and only between two Chinese characters
        if left in _LATIN or right in _LATIN:
            assert f"{left} {right}" in text


@given(st.lists(st.one_of(_cjk_token, _latin_token), min_size=1, max_size=12))
def test_caption_lines_join_with_a_space_except_between_chinese_characters(parts):
    text = transcript._cjk_join(parts)
    assert not re.search(r"[一-鿿] [一-鿿]", text)
    assert text.replace(" ", "") == "".join(parts)
    assert text.split() == text.split(" ")  # single spaces, none at the ends


# ── The radar's muted topics match whole words (4b8283a) ─────────

_ascii_tag = st.text(alphabet=_LOWER, min_size=2, max_size=6)


@given(_ascii_tag, st.text(alphabet=_LOWER + "0123456789", min_size=1, max_size=4), st.sampled_from([" ", "，", "。", "(", "/", "中文"]))
def test_a_tag_is_found_as_a_word_of_its_own_only(tag, glue, boundary):
    """"ai" muted the items about "openai" and "email"."""
    assert not radar.tag_in_text(tag, radar._fold(f"{glue}{tag}"))
    assert not radar.tag_in_text(tag, radar._fold(f"{tag}{glue}"))
    assert radar.tag_in_text(tag, radar._fold(f"{glue}{boundary}{tag}{boundary}{glue}"))
    assert radar.tag_in_text(tag, radar._fold(tag.upper()))


@given(st.text(alphabet="車評測向量", min_size=2, max_size=4), st.text(alphabet="這是一篇的文章abc ", max_size=8), st.text(alphabet="這是一篇的文章abc ", max_size=8))
def test_a_chinese_tag_is_found_anywhere(tag, before, after):
    assert radar.tag_in_text(radar._fold(tag), radar._fold(before + tag + after))


@given(st.text(max_size=30), st.text(max_size=60), st.text(alphabet=_LOWER + "車評", min_size=1, max_size=5))
def test_the_address_of_an_item_never_mutes_it(title, content, tag):
    """Every Google News link has "google" in it: the pre-gate reads the title and the opening only."""
    index = [(radar._fold(tag), 0.0, True)]
    hit = radar.muted_tag_hit(title, content, index)
    assert hit is None or radar.tag_in_text(hit, radar._fold(f"{title} {content[:radar.PREGATE_CONTENT_CHARS]}"))


# ── Every item is exactly one kind (the 類型 filter and its counts) ──

@given(st.one_of(st.none(), st.text(max_size=40), pages().map(_plain), st.integers()),
       st.one_of(st.none(), st.sampled_from(["web", "youtube", "github", "threads", "x", "reel", "note", ""]), st.text(max_size=8)))
def test_every_item_is_exactly_one_kind(url, source_type):
    assert database.item_kind(url, source_type) in database.ITEM_KINDS


# ── A failure always comes with something to tell the person (ade4e7a, 49b4787) ──

@given(st.one_of(st.none(), st.integers(-1, 700)), st.text(max_size=120))
def test_every_failure_translates_to_a_kind_and_a_hint(status, message):
    told = error_translate.translate(status, message)
    assert set(told) == {"kind", "hint", "action_required", "fix_url"}
    assert told["kind"] and told["hint"].strip()
    assert "{status}" not in told["hint"]


# ── Keys never reach a message a person or a log reads (71cb11e, 8de0a0c) ──

_secret = st.text(alphabet=_LOWER + _LOWER.upper() + "0123456789-_", min_size=8, max_size=40)


@given(st.lists(_secret, min_size=1, max_size=3, unique=True), st.data())
def test_a_saved_key_never_survives_redaction(secrets, data):
    names = [f"property-{n}" for n in range(len(secrets))]
    try:
        for name, secret in zip(names, secrets, strict=True):
            ai_status.register_secret(name, secret)
        pieces = data.draw(st.lists(st.one_of(st.sampled_from(secrets), st.text(alphabet=_LOWER + " :=/?&sk-", max_size=12)),
                                    min_size=1, max_size=6))
        message = "".join(pieces)
        shown = ai_status.redact(message)
        for secret in secrets:
            assert secret not in shown
    finally:
        for name in names:
            ai_status.register_secret(name, "")


@given(_secret, _secret, st.lists(st.tuples(st.integers(0, 3), st.sampled_from([" ", ": ", "=", "/", "?", "&", "\n"])),
                                  min_size=1, max_size=4))
def test_a_saved_key_is_masked_whole_not_in_part(first, second, order):
    """Found here: a key holding `sk-` kept its beginning, and one that begins with another kept its end."""
    secrets = [first, second, f"{first}-sk-{second}", first + second]
    names = [f"property-{n}" for n in range(len(secrets))]
    try:
        for name, secret in zip(names, secrets, strict=True):
            ai_status.register_secret(name, secret)
        message = "key " + "".join(secrets[which] + gap for which, gap in order)
        assert ai_status.redact(message) == ("key " + "".join("***" + gap for _, gap in order))[:300]
    finally:
        for name in names:
            ai_status.register_secret(name, "")


@pytest.mark.parametrize("saved, message, shown", [
    (["sk-12345678"], "Invalid API key: sk-12345678-REAL-SECRET-999999", "Invalid API key: ***"),
    (["AIzaSy123456"], "API key AIzaSy1234567890ABCDEFGH invalid", "API key *** invalid"),
    (["12345678"], "Invalid key sk-123456789", "Invalid key ***"),
    (["very_long_prefix_1234567890_OVERLAP", "OVERLAP_secret_tail_123456"],
     "err very_long_prefix_1234567890_OVERLAP_secret_tail_123456 end", "err *** end"),
    (["myorg-sk-abcdefghijklmnop"], "key myorg-sk-abcdefghijklmnop rejected", "key *** rejected"),
    (["abcdefgh", "abcdefghij"], "bad abcdefghij here", "bad *** here"),
])
def test_a_key_next_to_or_across_another_is_hidden_with_it(saved, message, shown):
    """Found in review: hiding the saved keys first broke up a key that only looked like one, and
    two saved keys that overlap in the message left the end of the second showing."""
    names = [f"property-{n}" for n in range(len(saved))]
    try:
        for name, secret in zip(names, saved, strict=True):
            ai_status.register_secret(name, secret)
        assert ai_status.redact(message) == shown
    finally:
        for name in names:
            ai_status.register_secret(name, "")


@given(_secret, _secret, st.integers(1, 7), st.sampled_from(["", " ", "sk-", "-"]))
def test_two_saved_keys_that_overlap_leave_nothing_of_either(first, second, shared, before):
    names = ["property-0", "property-1"]
    overlapping = first[-shared:] + second  # the second key begins with the end of the first
    try:
        for name, secret in zip(names, [first, overlapping], strict=True):
            ai_status.register_secret(name, secret)
        assert ai_status.redact(f"err {before}{first}{second} end") in (f"err {before}*** end", "err *** end")
    finally:
        for name in names:
            ai_status.register_secret(name, "")


# ── Only public web addresses are fetched (71cb11e) ──────────────

_private_v4 = st.one_of(
    st.integers(0, 2**24 - 1).map(lambda n: ipaddress.IPv4Address((10 << 24) + n)),
    st.integers(0, 2**24 - 1).map(lambda n: ipaddress.IPv4Address((127 << 24) + n)),
    st.integers(0, 2**20 - 1).map(lambda n: ipaddress.IPv4Address((172 << 24) + (16 << 16) + n)),
    st.integers(0, 2**16 - 1).map(lambda n: ipaddress.IPv4Address((192 << 24) + (168 << 16) + n)),
    st.integers(0, 2**16 - 1).map(lambda n: ipaddress.IPv4Address((169 << 24) + (254 << 16) + n)),
    st.integers(0, 2**22 - 1).map(lambda n: ipaddress.IPv4Address((100 << 24) + (64 << 16) + n)),  # Tailscale's range
    st.integers(0, 2**24 - 1).map(ipaddress.IPv4Address),
)


def _spellings(address: ipaddress.IPv4Address) -> list[str]:
    mapped = ipaddress.IPv6Address(f"::ffff:{address}")
    return [str(address), f"[{mapped}]", f"[::ffff:{address}]", f"[{mapped.exploded}]",
            f"[2002:{int(address) >> 16:x}:{int(address) & 0xffff:x}::1]",   # 6to4 of the address
            f"[64:ff9b::{address}]"]                                          # NAT64 of the address


@given(_private_v4, st.sampled_from(["http", "https"]), st.sampled_from(["", "/", "/admin?x=1"]))
def test_an_address_inside_the_network_is_refused_however_it_is_written(address, scheme, path):
    for host in _spellings(address):
        with pytest.raises(network.UnsafeURL):
            network.validate_url(f"{scheme}://{host}{path}")


@given(st.sampled_from(["http://[::1]/", "http://[fe80::1]/", "http://[fc00::1]/", "http://[fd12:3456::1]/",
                        "http://0.0.0.0/", "http://[::]/", "http://localhost/", "http://LOCALHOST/",
                        "http://localhost.localdomain/x", "http://user@example.com/", "http://user:pw@example.com/",
                        "http://example.com:8080/", "http://example.com:22/", "ftp://example.com/", "file:///etc/passwd",
                        "gopher://example.com/", "//example.com/", "http://exa%mple.com/", "http:///x", ""]))
def test_local_names_credentials_other_ports_and_other_schemes_are_refused(url):
    assert not network.is_safe_url(url)


def _older_spellings(address: ipaddress.IPv4Address) -> list[str]:
    a, b, c, d = address.packed
    return [str(int(address)), hex(int(address)), f"0x{a:x}.{b}.{c}.{d}", f"0{a:o}.{b}.{c}.{d}",
            f"{a}.{(b << 16) | (c << 8) | d}", f"{a}.{b}.{(c << 8) | d}", f"{address}."]


@given(_private_v4, st.sampled_from(["", "/", "/admin?x=1"]))
def test_an_address_in_an_older_spelling_is_refused_before_anything_resolves_it(address, path):
    """Found here: `127.1`, `0x7f.0.0.1` and `2130706433` passed the check and were left to the connection."""
    for host in _older_spellings(address):
        assert not network.is_safe_url(f"http://{host}{path}"), host


@pytest.mark.parametrize("host", ["localhost.", "LOCALHOST.", "app.localhost", "a.b.localhost.", ".",
                                  "localhost。", "ｌｏｃａｌｈｏｓｔ", "app.localhost｡"])
def test_every_spelling_of_this_machine_is_refused(host):
    with pytest.raises(network.UnsafeURL):
        network.validate_url(f"http://{host}/")


@given(_private_v4, st.sampled_from(["。", "．", "｡"]), st.booleans())
def test_an_address_written_with_other_full_stops_or_digits_is_refused(address, stop, wide_digits):
    """Found in review: the HTTP client reads `127。0。0。1` as 127.0.0.1, and the check did not."""
    host = str(address).replace(".", stop)
    if wide_digits:
        host = host.translate({ord(digit): ord(digit) + 0xFEE0 for digit in "0123456789"})
    for url in (f"http://{host}/", f"http://{str(address).rsplit('.', 2)[0]}{stop}{int(address) & 0xffff}/"):
        with pytest.raises(network.UnsafeURL):  # the refusal itself: is_safe_url says no to any error
            network.validate_url(url)


# Hosts the HTTP client reads differently from Python, or cannot read at all: other full stops,
# full-width digits, a soft hyphen, a zero-width space.
_odd_hosts = st.text(alphabet="abc0179.-:@[]%\uff11\uff12\uff17\uff10\uff0e\u3002\uff61\xad\u200b\u3000 ", max_size=20)


@given(st.one_of(st.text(max_size=80),
                 st.builds("{}://{}{}".format, st.sampled_from(["http", "https", "HTTP"]), _odd_hosts, st.sampled_from(["", "/", "/a?b=1"]))))
@example("http://\uff11\uff12\uff17.\uff10.\uff10.\uff11/")
@example("http://localhost\xad/")
@example("https://exam\u200bple.com/a")
def test_a_refusal_is_always_the_same_kind_of_error(text):
    """Found in review: the HTTP client refuses a name it cannot read with an error of its own.
    Nothing that asks expects it: /api/ingest answered such an address with a 500."""
    try:
        network.validate_url(text)
    except network.UnsafeURL:
        pass


@pytest.mark.parametrize("address", ["http://\uff11\uff12\uff17.\uff10.\uff10.\uff11/", "http://localhost\xad/", "http://127\u30020\u30020\u30021/"])
def test_an_address_nothing_can_read_is_turned_down_at_the_door(address, monkeypatch):
    from fastapi.testclient import TestClient

    from app.config import settings
    from app.main import app
    from app.routers import ingest

    monkeypatch.setattr(ingest, "run_pipeline", lambda *args, **kwargs: pytest.fail("the address was let in"))
    with TestClient(app, headers={"Authorization": f"Bearer {settings.API_KEY}"}) as client:
        assert client.post("/api/ingest", json={"url": address}).status_code == 400


@pytest.mark.parametrize("url", ["https://example.com/", "https://1.1.1.1/", "https://[2606:4700:4700::1111]/",
                                 "https://123.example.com/", "https://xn--fiqs8s.example.com/", "https://0x.org/",
                                 "https://例子.example.com/路徑", "http://example.com:80/a?b=1"])
def test_public_addresses_are_still_let_through(url):
    assert network.is_safe_url(url)


@given(_private_v4, st.booleans(), st.booleans())
def test_the_connection_refuses_a_name_that_resolves_inside(address, mapped, beside_a_public_one):
    """The second of two checks: what a name resolves to is checked again, and one inside answer refuses all."""
    inside = f"::ffff:{address}" if mapped else str(address)
    answers = [inside, "93.184.216.34"] if beside_a_public_one else [inside]
    reached = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(network.socket, "getaddrinfo", lambda *_: [(0, 0, 0, "", (ip, 80)) for ip in answers])
        patch.setattr(network.SyncBackend, "connect_tcp", lambda self, ip, *rest: reached.append(ip))
        with pytest.raises(network.UnsafeURL):
            network.PublicSyncBackend().connect_tcp("looks-public.example", 80)
    assert not reached


@given(st.text(max_size=80))
def test_asking_whether_an_address_is_safe_never_fails(text):
    assert network.is_safe_url(text) in (True, False)


# ── A saved page runs nothing (a014c93, 5cf849b) ─────────────────

_HOSTILE = [
    "<script>alert(1)</script>", "<SCRIPT SRC=//evil.example/x.js></SCRIPT>", "<img src=x onerror=alert(1)>",
    "<svg onload=alert(1)>", "<svg><script>alert(1)</script></svg>", "<a href='javascript:alert(1)'>x</a>",
    "<a href=' JaVa\tScript:alert(1)'>x</a>", "<a href='&#106;avascript:alert(1)'>x</a>",
    "<iframe src='https://evil.example'></iframe>", "<iframe srcdoc='<script>alert(1)</script>'></iframe>",
    "<object data='x.swf'></object>", "<embed src='x.swf'>", "<form action='https://evil.example'><input name=q></form>",
    "<button formaction='javascript:alert(1)'>go</button>", "<meta http-equiv='refresh' content='0;url=https://evil.example'>",
    "<base href='https://evil.example/'>", "<body onload='alert(1)'>", "<div OnClick='alert(1)'>x</div>",
    "<math><style><img src=x onerror=alert(1)></style></math>", "<svg><style><![CDATA[</style><script>alert(1)</script>]]></style></svg>",
    "<!--<script>alert(1)</script>-->", "<![CDATA[<script>alert(1)</script>]]>", "<a ping='https://evil.example'>x</a>",
    "<svg><a><animate attributeName='href' values='javascript:alert(1)'/></a></svg>",
    "<video poster='javascript:alert(1)'></video>", "<a href='data:text/html,<script>alert(1)</script>'>x</a>",
    "<noscript><p title='</noscript><img src=x onerror=alert(1)>'></noscript>", "<p>ordinary text 內文</p>",
    "<html><head><title>t</title></head><body><p>x</p></body></html>", "<td background='javascript:alert(1)'>",
]


@given(st.lists(st.sampled_from(_HOSTILE), min_size=1, max_size=6), st.sampled_from(["https://example.com/a", "javascript:alert(1)", ""]))
def test_nothing_in_a_snapshot_runs_or_loads_another_document(parts, source_url):
    cleaned = snapshot._sanitize_and_inline_html("".join(parts), source_url)
    # Read the result the way it is written, then as a second parser would.
    for soup in (BeautifulSoup(cleaned, "html.parser"), BeautifulSoup(cleaned, "html5lib") if _has_html5lib() else None):
        if soup is None:
            continue
        assert not soup.find_all(list(snapshot._REMOVED_TAGS) + ["form"])
        for element in soup.find_all(True):
            for name, value in element.attrs.items():
                assert not name.lower().startswith("on"), (name, element)
                assert name.lower() not in snapshot._DROPPED_ATTRS, (name, element)
                if name.lower() in snapshot._URL_ATTRS:
                    assert not snapshot._runs_script(value), (name, value)
        for meta in soup.find_all("meta"):
            assert str(meta.get("http-equiv") or "").lower() not in ("refresh", "set-cookie")
        bases = soup.find_all("base")
        assert all(urlsplit(base.get("href", "")).scheme in ("http", "https") for base in bases) and len(bases) <= 1


def _has_html5lib() -> bool:
    return importlib.util.find_spec("html5lib") is not None


# ── Text clean-ups settle (d6b4180) ──────────────────────────────

@given(_pieces(list("ab $\\{}^_*`#\n") + ["\\frac", "\\times", "$$", "这", "个", "网", "络", "裡", "台"], max_size=30))
def test_cleaning_a_models_text_twice_changes_nothing_more(text):
    cleaned = zh_text.clean_model_artifacts(text)
    assert zh_text.clean_model_artifacts(cleaned) == cleaned
    fixed = zh_text.fix_simplified(text)
    assert zh_text.fix_simplified(fixed) == fixed


# ── A delivery's state survives being written down (f921de1) ─────

@given(st.sampled_from(["pending", "inflight", "retry"]), st.integers(0, 50), st.integers(0, 2**31), st.text(max_size=40))
def test_a_notification_state_reads_back_as_written(state, attempts, due, detail):
    marker = f"notify_v1:{state}:{attempts}" + (f":{due}:{detail}" if state == "retry" else "")
    assert database._parse_notification_state(marker) == (state, attempts, due if state == "retry" else 0)


@given(st.text(max_size=40))
def test_anything_else_in_that_column_is_not_a_notification_state(text):
    parsed = database._parse_notification_state(text)
    assert parsed is None or (text.startswith("notify_v1:") and parsed[0] in ("pending", "inflight", "retry"))
