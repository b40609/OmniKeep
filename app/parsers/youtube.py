import re
import time
import asyncio
from typing import Dict, Any, Optional, Tuple
from urllib.parse import urlparse, parse_qs
from app.network import public_http_client, validate_url

_YT_URL_IN_TEXT_RE = re.compile(
    r"https?://(?:(?:www|m|music)\.)?(?:youtube\.com/(?:watch\?[^\s<>\"'）】]+|shorts/[A-Za-z0-9_-]{11}[^\s<>\"'）】]*|live/[A-Za-z0-9_-]{11}[^\s<>\"'）】]*)|youtu\.be/[A-Za-z0-9_-]{11}[^\s<>\"'）】]*)",
    re.IGNORECASE,
)
_ORIG_LABEL_RE = re.compile(
    r"(?:原视频|原視頻|原片链接|原片連結|原影片|原版视频|原版影片|原片地址|原版链接|原版連結|original\s+video)\s*[:：]?\s*$",
    re.IGNORECASE,
)
_BGM_CONTEXT_RE = re.compile(
    r"(?:\b(?:music|bgm|soundtrack|audio\s+source|background\s+music)\b|配樂|配乐|背景音樂|背景音乐|片尾曲|片頭曲|片头曲)",
    re.IGNORECASE,
)
_NON_ORIG_CONTEXT_RE = re.compile(
    r"(?:下一集|上一集|上期|下期|推薦|推荐|更多影片|更多视频|相關影片|相关视频|播放清單|播放列表|playlist|next\s+video|prev(?:ious)?\s+video|subscribe|訂閱|订阅)\s*[:：]?\s*$",
    re.IGNORECASE,
)


def extract_original_video_url(description: str, current_video_id: str = "") -> Optional[Tuple[str, bool]]:
    """Extract an original YouTube video link from a reposted video's description (F4).

    Returns `(canonical_watch_url, is_explicit_label)` or `None`:
    - Explicit Chinese original-video labels (`原视频：`, `原片链接：`, `原影片：`) and exact
      `original video:` return `is_explicit_label=True`.
    - Bare/generic links (including English `Source:` / `Original:`) require passing the caller's
      duration check (`is_explicit_label=False`), and links annotated as BGM/music/next-episode
      are ignored altogether.
    """
    desc = (description or "").strip()
    if not desc:
        return None

    candidates: list[Tuple[str, int, str]] = []  # (video_id, start_pos, clean_url)
    seen_ids: set[str] = set()
    for match in _YT_URL_IN_TEXT_RE.finditer(desc):
        raw_u = match.group(0).rstrip(".,);!?'\"】）")
        vid = extract_video_id(raw_u) or ""
        if not vid or len(vid) != 11 or vid == (current_video_id or ""):
            continue
        watch_url = f"https://www.youtube.com/watch?v={vid}"
        prefix = desc[max(0, match.start() - 60):match.start()]
        # Check same line or immediately preceding non-empty line
        recent_lines = [ln.strip() for ln in prefix.splitlines() if ln.strip()][-2:]
        if any(_BGM_CONTEXT_RE.search(ln) for ln in recent_lines):
            continue
        tail_ctx = "\n".join(recent_lines)
        if _ORIG_LABEL_RE.search(tail_ctx) or any(_ORIG_LABEL_RE.search(ln) for ln in recent_lines):
            return watch_url, True
        if vid not in seen_ids:
            seen_ids.add(vid)
            candidates.append((vid, match.start(), watch_url))

    if len(candidates) == 1:
        _, pos, watch_url = candidates[0]
        prefix = desc[max(0, pos - 60):pos]
        recent_lines = [ln.strip() for ln in prefix.splitlines() if ln.strip()][-2:]
        if any(_NON_ORIG_CONTEXT_RE.search(ln) or _BGM_CONTEXT_RE.search(ln) for ln in recent_lines):
            return None
        return watch_url, False
    return None

def is_youtube_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in ("youtube.com", "youtu.be"))

def is_youtube_shorts_url(url: str) -> bool:
    if not is_youtube_url(url):
        return False
    path = (urlparse(url).path or "").lower()
    return path.startswith("/shorts/")

def extract_video_id(url: str) -> Optional[str]:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    if (parsed.hostname or "").lower() == "youtu.be":
        return parsed.path.lstrip("/").split("/")[0]
    if "v" in qs:
        return qs["v"][0]
    m = re.match(r"^/(?:shorts|embed|v|live)/([A-Za-z0-9_-]{11})", parsed.path)
    return m.group(1) if m else None

def unavailable_reason(oembed_status: int, ytdlp_error: str) -> str:
    """Why the video cannot be watched by anyone, or "" when it may still open later.

    Only when YouTube's own oEmbed says so as well: yt-dlp also fails for passing reasons
    (a bot check, a sign-in wall), and then oEmbed still answers with the title.
    """
    message = (ytdlp_error or "").lower()
    if oembed_status in (401, 403) and "private video" in message:
        return "影片設為私人"
    if oembed_status in (400, 404):
        return "影片不存在或已被移除"
    return ""


# What yt-dlp read a moment ago, so the ingest API's length check (app/routers/ingest.py) and the
# pipeline right after it do not both wait for it. Kept a few minutes, for a handful of videos.
_RECENT: Dict[str, Any] = {}
_RECENT_SECONDS = 300.0


def _remember(url: str, data: Dict[str, Any]) -> None:
    now = time.monotonic()
    for key in [k for k, (at, _) in _RECENT.items() if now - at > _RECENT_SECONDS]:
        del _RECENT[key]
    if len(_RECENT) >= 32:
        _RECENT.pop(next(iter(_RECENT)))
    _RECENT[url] = (now, dict(data))


def _recalled(url: str) -> Optional[Dict[str, Any]]:
    entry = _RECENT.get(url)
    if entry and time.monotonic() - entry[0] <= _RECENT_SECONDS:
        return dict(entry[1])
    return None


async def fetch_youtube_metadata(url: str) -> Dict[str, Any]:
    """
    Fetch comprehensive YouTube metadata with fast fallback to oEmbed.
    Extracts title, author, description, tags, and thumbnail without heavy downloads.
    """
    validate_url(url)
    if not is_youtube_url(url):
        raise ValueError("Unsupported YouTube host")
    recalled = _recalled(url)
    if recalled is not None:
        return recalled
    video_id = extract_video_id(url)
    default_thumb = f"https://img.youtube.com/vi/{video_id}/hqdefault.jpg" if video_id else ""
    
    data = {
        "url": url,
        # Only when neither yt-dlp nor oEmbed answered (no network, say): never a bare "YouTube Video".
        "title": f"YouTube 影片 {video_id}" if video_id else "YouTube 影片",
        "author": "",
        "cover_image": default_thumb,
        "video_id": video_id or "",
        "description": "",
        "duration": 0,
        "tags": []
    }

    # 1. Primary: yt-dlp fast metadata extraction (skip-download)
    ytdlp_error = ""
    try:
        from app.parsers.media_network import PublicYoutubeDL
        ydl_opts = {
            'skip_download': True,
            'quiet': True,
            'no_warnings': True,
            'extract_flat': False,
            'socket_timeout': 8,
        }
        def _get_info():
            with PublicYoutubeDL(ydl_opts) as ydl:
                return ydl.extract_info(url, download=False)
        info = await asyncio.to_thread(_get_info)
        if info:
            data["title"] = info.get("title") or data["title"]
            data["author"] = info.get("uploader") or info.get("channel") or data["author"]
            data["cover_image"] = info.get("thumbnail") or data["cover_image"]
            data["description"] = info.get("description") or ""
            data["duration"] = int(info.get("duration") or 0)
            data["tags"] = info.get("tags") or []
            # Kept for app/parsers/transcript.py & K5 public-availability check, so no second extraction is needed.
            for key in ("subtitles", "automatic_captions", "language", "live_status", "is_live", "chapters", "availability"):
                data[key] = info.get(key)
            _remember(url, data)
            return data
    except Exception as exc:
        ytdlp_error = str(exc)

    # 2. Fallback: Official oEmbed if yt-dlp fails (a sign-in or bot check, for one)
    try:
        async with public_http_client(timeout=8.0) as client:
            resp = await client.get(
                "https://www.youtube.com/oembed",
                # the watch address: oEmbed answers for it whatever form the link had (Shorts, youtu.be)
                params={"url": f"https://www.youtube.com/watch?v={video_id}" if video_id else url, "format": "json"}
            )
            gone = unavailable_reason(resp.status_code, ytdlp_error)
            if gone:
                data["unavailable"] = gone
            if resp.status_code == 200:
                js = resp.json()
                data["title"] = js.get("title", data["title"])
                data["author"] = js.get("author_name", "")
                data["cover_image"] = js.get("thumbnail_url", default_thumb)
    except Exception:
        pass

    return data
