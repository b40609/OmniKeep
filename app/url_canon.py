"""The canonical form of a link, so the same page behind different links is spotted.

Used by app.database.normalize_canonical_url (item lookups, citations, the queue's
"already collected?" check) and the radar's dedupe. Rules, in the spirit of Miniflux's
urlcleaner and the ClearURLs rule set:

- Tracking parameters are dropped (utm_*, fbclid, gclid, igsh, si, ...); every other
  parameter is kept, sorted, so ?v=, ?id= and ?p= still tell pages apart.
- Platforms whose links carry the identity in a known place get one form each:
  YouTube https://www.youtube.com/watch?v=ID, X https://x.com/user/status/ID,
  Threads https://www.threads.net/@user/post/ID, GitHub https://github.com/owner/repo,
  Instagram and TikTok without any query.
- Scheme and host are lower-cased (ASCII letters only, as SQLite does it, so that a stored
  link can be found by its canonical form), default ports, fragments and a trailing slash go.

Short links (t.co, b23.tv, lnkd.in) are left as they are: telling where they lead
needs a request.
"""
import re
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit

TRACKING_PREFIXES = ("utm_", "mtm_", "pk_", "hsa_", "__hs")
TRACKING_PARAMS = frozenset({
    # ad and click ids
    "fbclid", "gclid", "gclsrc", "dclid", "gbraid", "wbraid", "yclid", "msclkid", "twclid", "ttclid",
    "li_fat_id", "rb_clickid", "s_cid", "cmpid", "_openstat",
    # newsletters and marketing tools
    "mc_cid", "mc_eid", "_hsenc", "_hsmi", "hsctatracking", "oly_anon_id", "oly_enc_id",
    "vero_conv", "vero_id", "wickedid", "ref", "ref_src", "ref_url",
    # share buttons of social apps (YouTube's own feature/pp go with its video-id rule)
    "igshid", "igsh", "mibextid", "rdid", "si",
    # Bilibili and Taobao-style share ids
    "spm", "scm", "spm_id_from", "from_spmid", "vd_source", "share_source", "share_medium",
    "share_plat", "share_session_id", "share_tag", "share_from", "unique_k", "bbid",
})

_YOUTUBE_HOSTS = {"youtube.com", "m.youtube.com", "music.youtube.com", "youtube-nocookie.com", "youtu.be"}
_X_HOSTS = {"x.com", "twitter.com", "mobile.twitter.com", "mobile.x.com"}
_NO_QUERY_HOSTS = {"instagram.com", "tiktok.com", "threads.net", "threads.com"}
_YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
# A link ends at a space, a quote or Chinese punctuation.
_LINK_IN_TEXT = re.compile(r'[hH][tT][tT][pP][sS]?://[^\s<>"（）「」『』，。、；！？]+')
_OPENER = {")": "(", "]": "["}
_RUN = re.compile(r"[^\x00-\x20\x7f]+")
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _fold(text: str) -> str:
    """Lower-case the way SQLite's lower() and LIKE do: ASCII letters only. str.lower() also moves
    letters outside ASCII (the Kelvin sign becomes `k`, a dotted capital I becomes two characters), and a
    canonical form made with it named text that no stored link holds."""
    return text.translate(_ASCII_LOWER)


def _host(parts) -> str:
    """The host of a split link, folded. urlsplit's own .hostname lower-cases every letter."""
    hostinfo = parts.netloc.rpartition("@")[2]
    _, bracket, inside = hostinfo.partition("[")
    return _fold(inside.partition("]")[0] if bracket else hostinfo.partition(":")[0])


def _bare(host: str) -> str:
    return host[4:] if host.startswith("www.") else host


def _is_tracking(name: str) -> bool:
    lowered = name.lower()
    return lowered in TRACKING_PARAMS or lowered.startswith(TRACKING_PREFIXES)


def _youtube_id(host: str, path: str, params: list) -> Optional[str]:
    if host == "youtu.be":
        candidate = path.lstrip("/").split("/")[0]
    else:
        candidate = next((v for k, v in params if k == "v"), "")
        if not candidate:
            m = re.match(r"^/(?:shorts|embed|v|live)/([^/?#]+)", path)
            candidate = m.group(1) if m else ""
    return candidate if _YOUTUBE_ID.match(candidate or "") else None


def _link_in(text: str) -> str:
    """The link in `text`, or `text` itself when it holds none.

    Brackets a link opens belong to it (.../wiki/Rust_(video_game)): cutting at the first one
    made every such page of a site the same page. A bracket it did not open ends it
    ("(see https://example.com/a)"), and out of a sentence it also loses the full stop or comma
    the sentence put after it. A link on its own keeps its last character, whatever it is."""
    found = _LINK_IN_TEXT.search(text)
    if not found:
        return text
    link, depth = found.group(0), {"(": 0, "[": 0}
    user = re.match(r"[^/]*//[^/?#]*@", link)  # "user@" before the host: it is not kept
    for at, char in enumerate(link):
        if user and at == user.end():
            depth = dict.fromkeys(depth, 0)  # so a bracket opened in it closes nothing after it
        if char in depth:
            depth[char] += 1
        elif char in _OPENER:
            if not depth[_OPENER[char]]:
                link = link[:at]
                break
            depth[_OPENER[char]] -= 1
    return link if link == text else link.rstrip(".,;:!?'")


def canonical_url(url: str, repo_level: bool = True) -> str:
    """The canonical form of `url`; '' for empty input. Text around a link is ignored.

    repo_level folds every GitHub page into its repository (a release, an issue and the README
    all name the same project), which is what citations and the queue want. The radar compares
    pages, where a new release is new: it passes repo_level=False.
    """
    if not url:
        return ""
    clean = _link_in(url.strip())
    try:
        parts = urlsplit(clean)
    except ValueError:
        return clean
    scheme, host = parts.scheme, _host(parts)
    # Only what _link_in took for a link is one; anything else is a note. urlsplit reads more as
    # a link than that (it takes tabs and line breaks out wherever they are, and lets a host
    # start with a quote or be a space), and what it made of such text was not what was typed:
    # it changed when read again, and it named pieces the stored text does not have.
    if not _LINK_IN_TEXT.match(clean) or not host:
        return re.sub(r"[/\s]+$", "", clean.split("#", 1)[0])
    bare = _bare(host)
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"[{host}]" if ":" in host else host  # an IPv6 address keeps its brackets
    if port not in (None, 80, 443):
        netloc += f":{port}"
    path = parts.path or ""
    params = parse_qsl(parts.query, keep_blank_values=True)

    if bare in _YOUTUBE_HOSTS:
        video = _youtube_id(bare, path, params)
        if video:
            return f"https://www.youtube.com/watch?v={video}"
    if bare in _X_HOSTS:
        m = re.match(r"^/([^/]+)/status(?:es)?/(\d+)", path)
        if m:
            return f"https://x.com/{m.group(1).lower()}/status/{m.group(2)}"
    if bare in ("threads.net", "threads.com"):
        m = re.match(r"^/(@[^/]+)/post/([^/]+)", path)
        if m:
            return f"https://www.threads.net/{_fold(m.group(1))}/post/{m.group(2)}"
    if bare == "github.com":
        m = re.match(r"^/([^/]+)/([^/]+)(/.*)?$", path)
        repo = re.sub(r"(?:\.[gG][iI][tT])+$", "", m.group(2)) if m else ""
        if m and repo:
            if repo_level:
                return f"https://github.com/{_fold(m.group(1))}/{_fold(repo)}"
            # Owner and repository names ignore case; the rest of the path (tags, files) may not.
            scheme, netloc = "https", "github.com"
            path = f"/{_fold(m.group(1))}/{_fold(repo)}{m.group(3) or ''}"

    path = re.sub(r"(?:/|\.git)+$", "", path)
    if bare in _NO_QUERY_HOSTS:
        params = []
    kept = sorted((k, v) for k, v in params if not _is_tracking(k))
    query = urlencode(kept, doseq=True)
    return f"{scheme}://{netloc}{path}" + (f"?{query}" if query else "")


def search_key(canon: str) -> str:
    """A piece of text every stored link with this canonical form contains (lower-cased),
    to narrow a LIKE search before comparing canonical forms exactly."""
    if not canon:
        return ""
    m = re.match(r"^https://www\.youtube\.com/watch\?v=([A-Za-z0-9_-]{11})$", canon)
    if m:
        return m.group(1).lower()
    m = re.match(r"^https://x\.com/[^/]+/status/(\d+)$", canon)
    if m:
        return m.group(1)  # the number alone: older links say /statuses/
    m = re.match(r"^https://www\.threads\.net/@[^/]+/post/([!-.0-~]+)$", canon)
    if m:
        return f"/post/{m.group(1).lower()}"
    try:
        parts = urlsplit(canon)
        host, path = (_host(parts), parts.path) if _LINK_IN_TEXT.match(canon) else ("", "")
    except ValueError:
        host, path = "", ""
    bare = _bare(host)
    # The longest run of characters that every stored link has in one piece, folded the way
    # SQLite folds the stored link (canonical_url folds the same way, so a host or a user name
    # outside ASCII is there as typed). Host and path are not always side by side (":443" may
    # stand between them), and neither are a repository and the rest of its path (".git").
    if not host:
        pieces = canon  # a note, not a link: the text itself
    elif bare == "github.com" and (m := re.match(r"^(/[^/]+/[^/]+)(.*)$", path)):
        pieces = f"{bare} {m.group(1)} {m.group(2)}"
    elif bare == "threads.net":
        pieces = f"threads. {path}"  # stored as threads.net or threads.com
    else:
        pieces = f"{bare} {path}"
    # A link whose host and path hold nothing to look for (a control character) still has "://".
    return _fold(max(_RUN.findall(pieces), key=len, default="://" if host else ""))
