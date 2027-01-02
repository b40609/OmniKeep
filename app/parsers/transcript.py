"""What is said in a video: its subtitles, else its audio transcribed on this machine.

The common order (video summarizers, transcript tools): the uploader's subtitles first, then the
site's automatic captions in the video's own language, and only when there are none, the audio
downloaded and transcribed with faster-whisper. Before 2026-11-09 a YouTube video was analysed from
its title and description alone whenever no Gemini video connection was set (41 of 44 saved videos).

A transcript that could not be read is reported as "failed" with a reason, never replaced by the
description: the pipeline then keeps the item as a fetch failure and app/refetch.py tries again. A
video whose audio has no speech is "no_speech", which is an answer, not a failure.

The text carries a [MM:SS] mark about every 30 seconds (subtitle timings, or the start of Whisper's
segments), and a "### [MM:SS] title" heading for each chapter the video declares, so an analysis can
say where something is said.
"""
import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from app.video_status import ATTACHED_VIDEO_MISSING

logger = logging.getLogger("omnikeep.transcript")

TRANSCRIPT_MISSING = "（影片逐字稿這次沒有讀到，OmniKeep 稍後會自動再試）"
MAX_STT_SECONDS = 2 * 3600  # longer audio is transcribed up to here (float32 16 kHz: about 460 MB)
MAX_CHARS = 60000  # kept in content_raw; the analysis prompt takes less
PREFERRED_LANGS = ("zh-Hant", "zh-TW", "zh-HK", "zh", "zh-Hans", "zh-CN", "en", "en-US", "en-GB", "ja", "ko")
TRACK_EXTS = ("json3", "vtt", "srt")
SOURCE_LABELS = {"subtitles": "上傳者字幕", "auto": "平台自動字幕", "stt": "本機語音轉錄"}

# One transcription at a time, and the model is swapped only under it (app/parsers/reel.py keeps one
# model in VRAM). Reentrant: picking the model takes it again inside a transcription.
_stt_lock = threading.RLock()
STAMP_EVERY = 30  # seconds between [MM:SS] marks
Segment = Tuple[Optional[float], Optional[float], str]  # start, end (seconds), text


_TS_RE = re.compile(r"\[(\d{1,2}:\d{2}(?::\d{2})?)\]")


def _truncate_transcript(full_text: str, max_chars: int = MAX_CHARS) -> Tuple[str, bool, int, str]:
    """Keep at most max_chars while recording exact truncation metadata (F3)."""
    total = len(full_text)
    if total <= max_chars:
        return full_text, False, total, ""
    cut = full_text[:max_chars]
    stamps = _TS_RE.findall(cut)
    last_ts = f"[{stamps[-1]}]" if stamps else ""
    return cut, True, total, last_ts


@dataclass
class Transcript:
    status: str  # "ok" | "no_speech" | "failed"
    text: str = ""
    source: str = ""  # key of SOURCE_LABELS
    language: str = ""
    reason: str = ""
    truncated: bool = False
    char_truncated: bool = False
    total_chars: int = 0
    last_timestamp: str = ""

    def section(self) -> str:
        """The block appended to content_raw."""
        if self.status == "ok":
            notes: List[str] = []
            if self.truncated:
                notes.append(f"只轉錄前 {MAX_STT_SECONDS // 3600} 小時")
            if self.char_truncated:
                at = f"至 {self.last_timestamp}" if self.last_timestamp else ""
                notes.append(f"原總長 {self.total_chars:,} 字，僅收錄前 {len(self.text):,} 字{at}")
            cut = f"（{'；'.join(notes)}）" if notes else ""
            lang = f"，{self.language}" if self.language else ""
            return f"## 影片逐字稿（{SOURCE_LABELS.get(self.source, self.source)}{lang}）{cut}\n{self.text}"
        if self.status == "no_speech":
            if "沒有音軌" in (self.reason or ""):
                return "## 影片逐字稿\n（影片沒有音軌，無語音內容可轉錄）"
            return "## 影片逐字稿\n（影片沒有字幕，音訊裡也沒有辨識到口語內容）"
        return f"## 影片逐字稿\n{TRANSCRIPT_MISSING}\n原因：{self.reason}"


def _short(exc: BaseException) -> str:
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).replace("ERROR: ", "").strip()
    text = re.sub(r"https?://\S+", "", text)
    return (text.splitlines() or [type(exc).__name__])[0][:160] or type(exc).__name__


# ── subtitles ──────────────────────────────────────────────────────────────────

def _base(lang: str) -> str:
    return lang.split("-")[0].lower()


def pick_track(info: Dict[str, Any]) -> Optional[Tuple[str, str, Dict[str, Any]]]:
    """(source, language, format entry) of the best text track, or None.

    The uploader's subtitles: the video's own language first, then Chinese, English and so on.
    Automatic captions: only "<the video's language>-orig", the speech recognition of what is said.
    Any other automatic track is a machine translation, and "-orig" alone is no proof: a Mandarin
    video (language zh-Hant) offered only "en-orig", an English translation (seen 2026-11-09). With
    the language unknown, automatic captions are not used at all; the audio is transcribed instead.
    """
    original = (info.get("language") or "").strip()
    manual = {k: v for k, v in (info.get("subtitles") or {}).items() if v and k not in ("live_chat", "rechat")}
    auto = {k: v for k, v in (info.get("automatic_captions") or {}).items() if v}

    def best_format(formats: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        for ext in TRACK_EXTS:
            for fmt in formats:
                if fmt.get("ext") == ext and fmt.get("url"):
                    return fmt
        return None

    manual_order = []
    if original:
        manual_order += [k for k in manual if k == original] + [k for k in manual if _base(k) == _base(original)]
    manual_order += [k for pref in PREFERRED_LANGS for k in manual if k == pref]
    manual_order += list(manual)
    for lang in dict.fromkeys(manual_order):
        fmt = best_format(manual[lang])
        if fmt:
            return "subtitles", lang, fmt

    auto_order = [k for k in auto if original and k.endswith("-orig")
                  and _base(k.removesuffix("-orig")) == _base(original)]
    for lang in auto_order:
        fmt = best_format(auto[lang])
        if fmt:
            return "auto", lang.removesuffix("-orig"), fmt
    return None


def _cjk_join(parts: List[str]) -> str:
    out = ""
    for part in parts:
        if out and not (re.search(r"[　-鿿＀-￯]$", out) and re.match(r"[　-鿿＀-￯]", part)):
            out += " "
        out += part
    return out


def _json3_event_text(segs: List[Dict[str, Any]]) -> str:
    """One json3 event's text. YouTube's speech recognition writes every Chinese token with a
    leading space (seen 2026-11-29: ['AI', ' 已', ' 经', ' 把']); kept, the transcript read
    "已 经 把 战 术" and the screen text could no longer be matched against it (app/parsers/screen.py
    pairs Chinese characters). The space before a token is dropped only between two CJK characters."""
    out = ""
    for seg in segs:
        piece = seg.get("utf8", "")
        if out and piece[:1] == " " and re.search(r"[　-鿿＀-￯]$", out) and re.match(r" +[　-鿿＀-￯]", piece):
            piece = piece.lstrip(" ")
        out += piece
    return out


_CUE_TIME = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})")


def _cue_seconds(text: str) -> Optional[float]:
    match = _CUE_TIME.search(text)
    if not match:
        return None
    hours, minutes, seconds, fraction = match.groups()
    return int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds) + int(fraction.ljust(3, "0")) / 1000


def track_segments(body: str, ext: str) -> List[Segment]:
    """(start, start, line) of a json3 / WebVTT / SRT subtitle file, without tags or rolling repeats."""
    lines: List[Tuple[Optional[float], str]] = []
    if ext == "json3":
        try:
            events = json.loads(body).get("events") or []
        except ValueError:
            return []
        for event in events:
            text = _json3_event_text(event.get("segs") or []).strip()
            start = event.get("tStartMs")
            at = start / 1000 if isinstance(start, (int, float)) else None
            lines.extend((at, t.strip()) for t in text.splitlines() if t.strip())
    else:
        rows = body.splitlines()
        at, in_cue = None, False
        for index, raw in enumerate(rows):
            line = raw.strip()
            if "-->" in line:
                at, in_cue = _cue_seconds(line.split("-->")[0]), True
                continue
            if not line:
                in_cue = False  # a cue ends at a blank line; the header, NOTE and STYLE blocks are outside
                continue
            if not in_cue or (line.isdigit() and index + 1 < len(rows) and "-->" in rows[index + 1]):
                continue  # outside a cue, or the number of the next SRT cue
            line = re.sub(r"<[^>]+>", "", line).strip()
            if line:
                lines.append((at, line))
    deduped: List[Segment] = []
    for at, line in lines:  # automatic captions repeat the previous line as the next one starts
        if not deduped or line != deduped[-1][2]:
            deduped.append((at, at, line))
    return deduped


def track_text(body: str, ext: str) -> str:
    """Plain text of a json3 / WebVTT / SRT subtitle file, without timings, tags or rolling repeats."""
    return _cjk_join([text for _, _, text in track_segments(body, ext)])


# ── timings ────────────────────────────────────────────────────────────────────

def stamp(seconds: float) -> str:
    """[MM:SS], or [H:MM:SS] from the first hour on."""
    total = max(0, int(seconds or 0))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"[{hours}:{minutes:02d}:{secs:02d}]" if hours else f"[{minutes:02d}:{secs:02d}]"


STAMP_RE = re.compile(r"^### \[[\d:]+\] .*$|\[\d{1,2}:\d{2}(?::\d{2})?\] ?", re.M)


def plain_text(text: str) -> str:
    """A timed transcript without its [MM:SS] marks and chapter headings."""
    return re.sub(r"\n{2,}", "\n", STAMP_RE.sub("", text)).strip()


def _chapters(raw: Any) -> List[Tuple[float, str]]:
    found = []
    for chapter in raw or []:
        try:
            start = float(chapter.get("start_time"))
        except (AttributeError, TypeError, ValueError):
            continue
        title = re.sub(r"\s+", " ", str(chapter.get("title") or "")).strip()
        if title:
            found.append((start, title[:120]))
    return sorted(found)


def timed_text(segments: List[Segment], chapters: Any = None, every: int = STAMP_EVERY) -> str:
    """Paragraphs of about `every` seconds, each starting with its [MM:SS], under yt-dlp's chapters
    ([{"start_time", "title"}, ...]) as "### [MM:SS] title" headings. Untimed lines join the paragraph."""
    marks = _chapters(chapters)
    blocks: List[str] = []
    para: List[str] = []
    para_start: Optional[float] = None
    chapter = -1

    def flush():
        if para:
            text = _cjk_join(para)
            blocks.append(f"{stamp(para_start)} {text}" if para_start is not None else text)
            para.clear()

    for start, _end, text in segments:
        text = (text or "").strip()
        if not text:
            continue
        at = float(start) if isinstance(start, (int, float)) else None
        if at is not None and marks:
            current = max((i for i, (begin, _) in enumerate(marks) if begin <= at + 1), default=-1)
            if current > chapter:
                flush()
                chapter = current
                blocks.append(f"### {stamp(marks[current][0])} {marks[current][1]}")
        if para and at is not None and para_start is not None and at - para_start >= every:
            flush()
        if not para:
            para_start = at
        para.append(text)
    flush()
    return "\n\n".join(blocks)


_opencc: Any = None


def to_traditional(text: str) -> str:
    """Simplified Chinese as Taiwan Traditional with Taiwan wording (OpenCC s2twp); as is without opencc."""
    global _opencc
    if _opencc is None:
        try:
            import opencc
            _opencc = opencc.OpenCC("s2twp")
        except Exception as exc:
            logger.warning("[Transcript] opencc is not available (%s); Simplified Chinese from the speech "
                           "recognition stays Simplified (pip install -r requirements.txt)", _short(exc))
            _opencc = False
    return _opencc.convert(text) if _opencc else text


# ── yt-dlp ─────────────────────────────────────────────────────────────────────

@contextmanager
def _session(url: str) -> Iterator[Dict[str, Any]]:
    from app.parsers.cookie_manager import ytdlp_cookie_opts
    with ytdlp_cookie_opts(url) as opts:
        yield opts


def _with_session(url: str, opts: Dict[str, Any], run: Callable[[Any], Any]) -> Any:
    """run(ydl) with this site's cookies, then once more without them (an expired session can fail
    where an anonymous request works)."""
    from app.parsers.media_network import PublicYoutubeDL
    with _session(url) as cookie_opts:
        try:
            with PublicYoutubeDL({**opts, **cookie_opts}) as ydl:
                return run(ydl)
        except Exception as exc:
            if not cookie_opts:
                raise
            logger.info("[Transcript] with the session failed (%s); trying without it", _short(exc))
    with PublicYoutubeDL(opts) as ydl:
        return run(ydl)


BASE_OPTS = {"quiet": True, "no_warnings": True, "noprogress": True, "socket_timeout": 15, "noplaylist": True}


def extract_info(url: str) -> Dict[str, Any]:
    return _with_session(url, {**BASE_OPTS, "skip_download": True},
                         lambda ydl: ydl.extract_info(url, download=False)) or {}


def _read_track(url: str, fmt: Dict[str, Any]) -> List[Segment]:
    def run(ydl):
        return ydl.urlopen(fmt["url"]).read().decode("utf-8", "replace")
    return track_segments(_with_session(url, dict(BASE_OPTS), run), fmt.get("ext", ""))


def _download_audio(url: str, folder: str) -> str:
    opts = {
        **BASE_OPTS,
        "format": "bestaudio[abr<=96]/bestaudio/worstaudio/best[vcodec=none]/worst[height>=240]/best",
        "outtmpl": os.path.join(folder, "audio.%(ext)s"),
        "overwrites": True,
    }
    _with_session(url, opts, lambda ydl: ydl.extract_info(url, download=True))
    found = [os.path.join(folder, f) for f in os.listdir(folder) if f.startswith("audio.") and not f.endswith(".part")]
    if not found:
        raise RuntimeError("音訊沒有下載下來")
    return found[0]


# ── speech to text ─────────────────────────────────────────────────────────────

_CUDA_FAILURE_MARKERS = ("cublas", "cudnn", "cuda", "out of memory", "cufft", "curand", "cusolver")


def probe_has_audio_stream(path: str) -> Optional[bool]:
    """Return True if media has at least one audio stream, False if video-only, None if ffprobe unavailable."""
    if not path or not os.path.exists(path):
        return None
    try:
        proc = subprocess.run(
            [
                "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-select_streams", "a",
                "-show_entries", "stream=codec_type", "-of", "csv=p=0", path,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return bool((proc.stdout or "").strip())


def _is_cuda_runtime_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _CUDA_FAILURE_MARKERS)


def stt_available(language: str = "") -> bool:
    """True when an isolated CPU STT backend (sherpa_qwen3) or faster-whisper model is usable."""
    from app.local_ai.config import runtime_config as _lar_cfg
    lar_cfg = _lar_cfg()
    if lar_cfg.enabled and not lar_cfg.testing:
        from app.local_ai.stt_worker import is_sherpa_qwen3_ready
        if is_sherpa_qwen3_ready():
            return True
    from app.parsers.reel import get_local_whisper_model
    return get_local_whisper_model(language) is not None


def _run_cpu_stt_worker(path: str, *, max_seconds: int, language: str, hotwords: str, cpu_threads: int) -> Optional[List[Segment]]:
    from app.parsers.reel import _stt_worker_client, chinese_or_unknown
    from app.local_ai.stt_worker import DEFAULT_CPU_WHISPER_MODEL
    res = _stt_worker_client().transcribe(
        path,
        model_name=DEFAULT_CPU_WHISPER_MODEL,
        backend="auto",
        language=language,
        hotwords=hotwords,
        max_duration_sec=max_seconds,
        device="cpu",
        cpu_threads=cpu_threads,
        timeout_s=float(max(600, max_seconds)),
    )
    if not res.get("ok"):
        logger.warning("[Transcript] isolated CPU stt_worker failed (%s); falling back to in-process STT", res.get("error"))
        return None
    raw_segs = res.get("segments") or []
    convert_tw = chinese_or_unknown(language)
    segs: List[Segment] = [
        (float(s), float(e), to_traditional(str(t).strip()) if convert_tw else str(t).strip())
        for s, e, t in raw_segs
        if str(t).strip()
    ]
    return segs if spoken(_cjk_join([text for _, _, text in segs])) else []


def transcribe_file(path: str, max_seconds: int = MAX_STT_SECONDS, language: str = "",
                    hotwords: str = "") -> List[Segment]:
    """What is said in an audio / video file as (start, end, text) ([] when there is no speech).
    language: what the video declares, "" when unknown. Raises when it cannot run."""
    if probe_has_audio_stream(path) is False:
        return []
    from app.local_ai.config import runtime_config as _lar_cfg
    lar_cfg = _lar_cfg()
    cpu_threads = 4
    if lar_cfg.enabled and not lar_cfg.testing:
        from app.parsers.reel import choose_stt_placement
        placement = choose_stt_placement()
        cpu_threads = placement.guest_threads
        if placement.device == "cpu":
            worker_segs = _run_cpu_stt_worker(
                path, max_seconds=max_seconds, language=language, hotwords=hotwords, cpu_threads=cpu_threads
            )
            if worker_segs is not None:
                return worker_segs
    import numpy as np
    from app.parsers import reel as reel_mod
    if reel_mod.get_local_whisper_model(language) is None:
        if lar_cfg.enabled and not lar_cfg.testing:
            worker_segs = _run_cpu_stt_worker(
                path, max_seconds=max_seconds, language=language, hotwords=hotwords, cpu_threads=cpu_threads
            )
            if worker_segs is not None:
                return worker_segs
        raise RuntimeError("本機語音轉文字（faster-whisper）沒有裝")
    cmd = ["ffmpeg", "-y", "-protocol_whitelist", "file,pipe", "-t", str(max_seconds), "-i", path,
           "-f", "f32le", "-ac", "1", "-ar", "16000", "pipe:1"]
    proc = subprocess.run(cmd, capture_output=True, timeout=600)
    if proc.returncode != 0:
        stderr_text = proc.stderr.decode("utf-8", "replace").strip()
        if "does not contain any stream" in stderr_text or "matches no streams" in stderr_text:
            return []
        raise RuntimeError("ffmpeg 解不開音訊：" + stderr_text[-160:])
    audio = np.frombuffer(proc.stdout, dtype=np.float32)
    if len(audio) < 8000:
        return []
    try:
        segments = reel_mod.transcribe_audio(audio, language, beam_size=5, vad_filter=True)
    except Exception as exc:
        if not _is_cuda_runtime_error(exc) or reel_mod._force_cpu_stt:
            raise
        logger.warning("[Transcript] CUDA STT failed (%s); switching to CPU and retrying immediately", _short(exc))
        with _stt_lock:
            reel_mod._force_cpu_stt = True
            reel_mod._unload()
        if lar_cfg.enabled and not lar_cfg.testing:
            from app.local_ai.stt_worker import is_sherpa_qwen3_ready
            if is_sherpa_qwen3_ready():
                worker_segs = _run_cpu_stt_worker(
                    path, max_seconds=max_seconds, language=language, hotwords=hotwords, cpu_threads=cpu_threads
                )
                if worker_segs is not None:
                    return worker_segs
        segments = reel_mod.transcribe_audio(audio, language, beam_size=5, vad_filter=True)
    return segments if spoken(_cjk_join([text for _, _, text in segments])) else []


# What Whisper writes for music, noise or silence (seen 2026-11-09: a music clip on X became "You").
HALLUCINATIONS = re.compile(
    r"(?i)^(you|thank you|thanks for watching|請不吝點贊.*|字幕由.*提供|謝謝觀看|謝謝大家|ご視聴ありがとうございました|music|音樂)$")


def spoken(text: str) -> bool:
    """False for an empty transcript or one that is only a known hallucination of Whisper."""
    words = [w for w in re.split(r"[\s。，、！？.,!?…]+", text) if w]
    if not words:
        return False
    if all(HALLUCINATIONS.match(w) for w in words) or HALLUCINATIONS.match(" ".join(words)):
        return False
    return len(re.sub(r"[\s\W_]+", "", text)) >= 6


# ── the transcript ─────────────────────────────────────────────────────────────

def _transcript_sync(url: str, info: Optional[Dict[str, Any]], extra_hotwords: str = "") -> Transcript:
    if not info or not any(k in info for k in ("subtitles", "automatic_captions")):
        try:
            info = extract_info(url)
        except Exception as exc:
            return Transcript("failed", reason=f"讀不到影片資訊：{_short(exc)}")
    track = pick_track(info)
    chapters = info.get("chapters")
    language = info.get("language") or ""
    if track:
        source, lang, fmt = track
        try:
            segments = _read_track(url, fmt)
        except Exception as exc:
            logger.warning("[Transcript] %s: subtitles %s could not be read (%s)", url, lang, _short(exc))
            segments = []
        if len(_cjk_join([text for _, _, text in segments])) >= 20:
            full = timed_text(segments, chapters)
            kept, char_cut, total_chars, last_ts = _truncate_transcript(full, MAX_CHARS)
            return Transcript("ok", kept, source, lang,
                              char_truncated=char_cut, total_chars=total_chars, last_timestamp=last_ts)
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        return Transcript("failed", reason="直播還沒結束")
    if not stt_available(language):
        return Transcript("failed", reason="影片沒有字幕，本機語音轉文字（faster-whisper）也沒有裝")
    folder = tempfile.mkdtemp(prefix="omni_audio_")
    try:
        try:
            audio = _download_audio(url, folder)
        except Exception as exc:
            return Transcript("failed", reason=f"音訊沒有下載到：{_short(exc)}")
        if probe_has_audio_stream(audio) is False:
            return Transcript("no_speech", reason="影片沒有音軌")
        try:
            from app.local_ai.stt_worker import extract_stt_hotwords
            hw = extract_stt_hotwords(
                str(info.get("title") or ""),
                info.get("tags"),
                f"{info.get('description') or ''} {extra_hotwords}".strip(),
            )
            segments = transcribe_file(audio, language=language, hotwords=hw) if hw else transcribe_file(audio, language=language)
        except Exception as exc:
            return Transcript("failed", reason=f"語音轉文字失敗：{_short(exc)}")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    if not segments:
        return Transcript("no_speech", reason="影片沒有字幕，音訊裡也沒有辨識到口語內容")
    duration = float(info.get("duration") or 0)
    full = timed_text(segments, chapters)
    kept, char_cut, total_chars, last_ts = _truncate_transcript(full, MAX_CHARS)
    return Transcript("ok", kept, "stt", language,
                      truncated=duration > MAX_STT_SECONDS,
                      char_truncated=char_cut, total_chars=total_chars, last_timestamp=last_ts)


async def get_transcript(url: str, info: Optional[Dict[str, Any]] = None, *, hotwords: str = "") -> Transcript:
    """The transcript of a video page that yt-dlp can open. info: yt-dlp's info, if already fetched."""
    result = await asyncio.to_thread(_transcript_sync, url, info, hotwords)
    if result.status == "ok":
        logger.info("[Transcript] %s: %s chars from %s", url, len(result.text), result.source)
    else:
        logger.warning("[Transcript] %s: %s %s", url, result.status, result.reason)
    return result


@dataclass(frozen=True)
class AttachedVideoOutcome:
    status: str  # "none" | "ok" | "no_speech" | "failed"
    section: str = ""
    reason: str = ""
    no_audio: bool = False
    source: str = ""


async def attached_video_transcript(
    media_url: str,
    *,
    fallback_urls: Iterable[str] = (),
) -> AttachedVideoOutcome:
    """Read an attached video, trying an alternate media URL on download failure.

    Never stays silent about an attached video: distinguishes speech read, no audio track,
    no spoken words (music/ambient), and actual fetch/STT failure with retryable marker.
    """
    candidates: List[str] = []
    for raw in (media_url, *fallback_urls):
        clean = (raw or "").strip()
        if clean and clean not in candidates:
            candidates.append(clean)
    if not candidates:
        return AttachedVideoOutcome("none")

    last_reason = ""
    for candidate in candidates:
        result = await get_transcript(candidate)
        if result.status == "ok":
            return AttachedVideoOutcome("ok", "\n\n" + result.section(), "", False, result.source)
        if result.status == "no_speech":
            no_audio = "沒有音軌" in (result.reason or "")
            if no_audio:
                note = "\n\n## 影片逐字稿\n（附帶的影片沒有音軌，無語音內容可轉錄）"
                reason = "附帶的影片沒有音軌"
            else:
                note = "\n\n## 影片逐字稿\n（附帶的影片沒有字幕，音訊裡也沒有辨識到口語內容）"
                reason = "附帶的影片沒有字幕，音訊裡也沒有辨識到口語內容"
            return AttachedVideoOutcome("no_speech", note, reason, no_audio, "")
        last_reason = result.reason or "原因不明"

    return AttachedVideoOutcome(
        "failed",
        f"\n\n## 影片逐字稿\n{ATTACHED_VIDEO_MISSING}：{last_reason}）\n{TRANSCRIPT_MISSING}",
        last_reason,
        False,
        "",
    )


async def attached_video_section(media_url: str) -> str:
    """The transcript block for a video attached to a post (X, Threads), "" when it has no speech.

    The post's own text is the main content there, so a transcript that fails is noted in the text
    instead of turning the post into a fetch failure."""
    if not media_url:
        return ""
    result = await get_transcript(media_url)
    if result.status == "ok":
        return "\n\n" + result.section()
    if result.status == "no_speech":
        return ""
    return f"\n\n## 影片逐字稿\n{ATTACHED_VIDEO_MISSING}：{result.reason}）"
