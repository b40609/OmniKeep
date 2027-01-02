"""Honest video reading statuses, Facebook /share/v/ routing, X attached video fixes, and reread tool."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app import database as db
from app import refetch
from app.parsers import reel, screen, transcript as tr, x_posts
from app.parsers.transcript import TRANSCRIPT_MISSING, Transcript
from app.pipeline import FETCH_FAILED_TAG, run_pipeline


AI_OK = {
    "category": "Inbox",
    "title_l1": "測試影片重點",
    "summary_l1": "這支影片說明核心工作流與關鍵比較。",
    "tech_tags": ["Video", "AI"],
    "deep_analysis": "## 最重要的 3 件事\n- **核心**：完整重點",
    "is_composite": False,
    "sub_entities": [],
}


def _stored(item_id):
    row = db.get_item_by_id(item_id)
    assert row is not None
    return row


def _provider(result=None):
    provider = AsyncMock()
    provider.generate_json = AsyncMock(return_value=dict(result or AI_OK))
    return provider


# ── 1. Honest status on pipeline / YouTube / blocked web ──────────────────────


@pytest.mark.asyncio
async def test_youtube_transcript_failure_marks_status_failed_not_done():
    meta = {"title": "壞掉的直播", "author": "頻道", "description": "說明", "cover_image": "", "duration": 600, "availability": "public"}
    provider = _provider()
    with patch("app.pipeline.fetch_youtube_metadata", new=AsyncMock(return_value=meta)), \
         patch("app.pipeline.get_transcript", new=AsyncMock(return_value=Transcript("failed", reason="This live stream recording is not available"))), \
         patch("app.pipeline.has_video_provider", return_value=False), \
         patch("app.pipeline.get_primary_provider", return_value=provider):
        item = await run_pipeline("https://www.youtube.com/watch?v=86bbfbOkC_Y")

    provider.generate_json.assert_not_awaited()
    stored = _stored(item["id"])
    assert stored["analysis_status"] == "failed"
    assert stored["summary_l1"].startswith(FETCH_FAILED_TAG)
    assert TRANSCRIPT_MISSING in stored["content_raw"]


@pytest.mark.asyncio
async def test_youtube_transcript_ok_without_screen_marks_partial_and_names_missing():
    meta = {"title": "有聲音缺畫面", "author": "頻道", "description": "說明", "cover_image": "", "duration": 600, "availability": "public"}
    said = Transcript("ok", "[00:00] 今天說明系統設計與架構細節。", "stt", "zh")
    provider = _provider()
    with patch("app.pipeline.fetch_youtube_metadata", new=AsyncMock(return_value=meta)), \
         patch("app.pipeline.get_transcript", new=AsyncMock(return_value=said)), \
         patch("app.pipeline.screen_notes", new=AsyncMock(return_value="")), \
         patch("app.pipeline.has_video_provider", return_value=False), \
         patch("app.pipeline.get_primary_provider", return_value=provider):
        item = await run_pipeline("https://www.youtube.com/watch?v=abc12345678")

    stored = _stored(item["id"])
    assert stored["analysis_status"] == "partial"
    assert "缺畫面" in stored["summary_l1"]
    assert "缺畫面" in stored["deep_analysis"]


@pytest.mark.asyncio
async def test_youtube_transcript_and_screen_both_ok_marks_done():
    meta = {"title": "聲畫俱全", "author": "頻道", "description": "說明", "cover_image": "", "duration": 600, "availability": "public"}
    said = Transcript("ok", "[00:00] 今天說明系統設計與架構細節。", "stt", "zh")
    notes = screen.section([(30.0, "投影片數據 95%")])
    provider = _provider()
    with patch("app.pipeline.fetch_youtube_metadata", new=AsyncMock(return_value=meta)), \
         patch("app.pipeline.get_transcript", new=AsyncMock(return_value=said)), \
         patch("app.pipeline.screen_notes", new=AsyncMock(return_value=notes)), \
         patch("app.pipeline.has_video_provider", return_value=False), \
         patch("app.pipeline.get_primary_provider", return_value=provider):
        item = await run_pipeline("https://www.youtube.com/watch?v=full1234567")

    stored = _stored(item["id"])
    assert stored["analysis_status"] == "done"


@pytest.mark.asyncio
async def test_youtube_no_speech_without_screen_is_failed():
    meta = {"title": "純音樂影片", "author": "頻道", "description": "鋼琴配樂", "cover_image": "", "duration": 180, "availability": "public"}
    provider = _provider()
    with patch("app.pipeline.fetch_youtube_metadata", new=AsyncMock(return_value=meta)), \
         patch("app.pipeline.get_transcript", new=AsyncMock(return_value=Transcript("no_speech"))), \
         patch("app.pipeline.has_video_provider", return_value=False), \
         patch("app.pipeline.get_primary_provider", return_value=provider):
        item = await run_pipeline("https://www.youtube.com/watch?v=nospeech123")

    stored = _stored(item["id"])
    assert stored["analysis_status"] == "failed"


@pytest.mark.asyncio
async def test_blocked_web_page_stays_private_and_reports_failure():
    x_js_page = ("We’ve detected that JavaScript is disabled in this browser. Please enable JavaScript "
                 "or switch to a supported browser to continue using x.com.")
    page = {"url": "https://x.com/u/status/1234567890", "title": "X", "content_raw": x_js_page,
            "cover_image": "", "author": "", "published_date": "", "raw_html": "", "http_status": 200}
    provider = _provider()
    with patch("app.pipeline.parse_web_page", new=AsyncMock(return_value=page)), \
         patch("app.pipeline.get_primary_provider", return_value=provider):
        item = await run_pipeline("https://x.com/u/status/1234567890")

    stored = _stored(item["id"])
    assert stored["analysis_status"] == "private"
    assert FETCH_FAILED_TAG in stored["summary_l1"]


# ── 2. Facebook /share/v/ routing and Reel dual-stream honesty ────────────────


@pytest.mark.parametrize("url, expected", [
    ("https://www.facebook.com/share/v/1DMLGh2KkM/?mibextid=wwXIfr", True),
    ("https://www.facebook.com/share/v/1FWwAPQ8b6/?mibextid=wwXIfr", True),
    ("https://m.facebook.com/share/v/abc123/", True),
    ("https://www.facebook.com/NASA/videos/1536636381659400/", True),
    ("https://www.facebook.com/watch/?v=1536636381659400", True),
    ("https://www.facebook.com/share/r/abc123/", True),
    ("https://www.facebook.com/share/p/12345/", False),
    ("https://www.facebook.com/somepage/posts/12345/", False),
    ("https://www.facebook.com/watch/", False),
])
def test_facebook_video_urls_route_to_reel_pipeline(url, expected):
    assert reel.is_video_reel_url(url) is expected


def _fake_reel_env(monkeypatch, isolated_runtime, *, info, tile_ok, audio_ok, vision_text="", audio_text="", has_audio=True):
    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def extract_info(self, url, download=True):
            if download:
                (isolated_runtime / "reel.mp4").write_bytes(b"mp4")
            return dict(info)

    @contextmanager
    def no_cookies(_url):
        yield {}

    monkeypatch.setattr(reel, "validate_url", lambda u: None)
    monkeypatch.setattr(reel, "ytdlp_cookie_opts", no_cookies)
    monkeypatch.setattr(reel, "PublicYoutubeDL", FakeYDL)
    monkeypatch.setattr(reel.tempfile, "mkdtemp", lambda prefix="": str(isolated_runtime))
    monkeypatch.setattr(reel.shutil, "rmtree", lambda *a, **k: None)
    monkeypatch.setattr(reel, "extract_scene_tile", lambda *a: tile_ok)
    monkeypatch.setattr(reel, "extract_audio_stream", lambda *a: audio_ok)
    monkeypatch.setattr(reel, "analyze_storyboard_vision", AsyncMock(return_value=vision_text))
    monkeypatch.setattr(reel, "transcribe_audio_stream", AsyncMock(return_value=audio_text))
    if hasattr(tr, "probe_has_audio_stream"):
        monkeypatch.setattr(tr, "probe_has_audio_stream", lambda _p: has_audio)


@pytest.mark.asyncio
async def test_reel_with_only_description_and_both_streams_empty_is_failed(monkeypatch, isolated_runtime):
    url = "https://www.facebook.com/share/v/1FWwAPQ8b6/"
    _fake_reel_env(
        monkeypatch, isolated_runtime,
        info={"title": "工具介紹", "description": "這段貼文有說明但影片雙流沒讀到", "uploader": "作者", "duration": 60},
        tile_ok=False, audio_ok=False, vision_text="", audio_text="",
    )
    provider = _provider()
    with patch("app.pipeline.get_primary_provider", return_value=provider):
        item = await run_pipeline(url)

    provider.generate_json.assert_not_awaited()
    stored = _stored(item["id"])
    assert stored["source_type"] == "reel"
    assert stored["analysis_status"] == "failed"
    assert TRANSCRIPT_MISSING in stored["content_raw"]


@pytest.mark.asyncio
async def test_reel_with_audio_only_missing_visual_is_partial(monkeypatch, isolated_runtime):
    url = "https://www.facebook.com/share/v/1D9xun7vAb/"
    _fake_reel_env(
        monkeypatch, isolated_runtime,
        info={"title": "安全漏洞示範", "description": "說明", "uploader": "作者", "duration": 90},
        tile_ok=True, audio_ok=True, vision_text="", audio_text="大家好今天示範一段間接提示詞注入攻擊",
    )
    provider = _provider()
    with patch("app.pipeline.get_primary_provider", return_value=provider):
        item = await run_pipeline(url)

    stored = _stored(item["id"])
    assert stored["source_type"] == "reel"
    assert stored["analysis_status"] == "partial"
    assert "缺畫面" in stored["summary_l1"]
    assert "缺畫面" in stored["deep_analysis"]


@pytest.mark.asyncio
async def test_reel_with_visual_only_missing_audio_is_partial(monkeypatch, isolated_runtime):
    url = "https://www.youtube.com/shorts/dQ9NDe3BaEk"
    _fake_reel_env(
        monkeypatch, isolated_runtime,
        info={"title": "無口播短片", "description": "說明", "uploader": "NASA", "duration": 20},
        tile_ok=True, audio_ok=False, vision_text="畫面顯示火箭分節圖", audio_text="", has_audio=False,
    )
    provider = _provider()
    with patch("app.pipeline.get_primary_provider", return_value=provider):
        item = await run_pipeline(url)

    stored = _stored(item["id"])
    assert stored["analysis_status"] == "partial"
    assert "缺聲音" in stored["summary_l1"]


@pytest.mark.asyncio
async def test_reel_with_both_audio_and_visual_is_done(monkeypatch, isolated_runtime):
    url = "https://www.facebook.com/share/v/1BothOk999/"
    _fake_reel_env(
        monkeypatch, isolated_runtime,
        info={"title": "完整影片", "description": "說明", "uploader": "作者", "duration": 45},
        tile_ok=True, audio_ok=True, vision_text="畫面列出三項開源專案", audio_text="今天介紹三個好用的自動化工具",
    )
    provider = _provider()
    with patch("app.pipeline.get_primary_provider", return_value=provider):
        item = await run_pipeline(url)

    stored = _stored(item["id"])
    assert stored["analysis_status"] == "done"


@pytest.mark.asyncio
async def test_rereading_facebook_share_v_updates_source_type_from_web_to_reel(monkeypatch, isolated_runtime):
    url = "https://www.facebook.com/share/v/1Upgrade001/"
    old_id = db.save_item({
        "url": url,
        "source_type": "web",
        "title_l1": "舊網頁預覽",
        "summary_l1": "舊摘要",
        "content_raw": "34字預覽",
        "analysis_status": "done",
    }, capture="public")
    _fake_reel_env(
        monkeypatch, isolated_runtime,
        info={"title": "完整影片", "description": "說明", "uploader": "作者", "duration": 45},
        tile_ok=True, audio_ok=True, vision_text="畫面卡片", audio_text="口播完整內容介紹",
    )
    provider = _provider()
    with patch("app.pipeline.get_primary_provider", return_value=provider):
        await run_pipeline(url)

    stored = _stored(old_id)
    assert stored["source_type"] == "reel"
    assert stored["analysis_status"] == "done"


# ── 3. Bilibili honest status ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_bilibili_without_subtitles_or_audio_marks_failed_not_done():
    fake_state = {
        "videoData": {
            "bvid": "BV1FailBili12",
            "title": "抓不到聲音的 B 站影片",
            "desc": "只有簡介",
            "duration": 300,
            "pic": "",
            "owner": {"name": "UP"},
            "subtitle": {"list": []},
        }
    }
    html = f"<html><body><script>window.__INITIAL_STATE__={json.dumps(fake_state)};</script></body></html>"

    class Resp:
        status_code = 200
        text = html
        url = "https://www.bilibili.com/video/BV1FailBili12"
        headers = {}

    client = AsyncMock()
    client.get = AsyncMock(return_value=Resp())
    client.__aenter__.return_value = client
    client.__aexit__.return_value = None

    provider = _provider()
    with patch("app.parsers.bilibili.public_http_client", return_value=client), \
         patch("app.pipeline.get_primary_provider", return_value=provider):
        item = await run_pipeline("https://www.bilibili.com/video/BV1FailBili12")

    provider.generate_json.assert_not_awaited()
    stored = _stored(item["id"])
    assert stored["analysis_status"] == "failed"
    assert TRANSCRIPT_MISSING in stored["content_raw"]


@pytest.mark.asyncio
async def test_bilibili_with_subtitles_but_no_visual_marks_partial():
    fake_state = {
        "videoData": {
            "bvid": "BV1PartBili12",
            "title": "有字幕缺畫面 B 站影片",
            "desc": "簡介",
            "duration": 300,
            "pic": "",
            "owner": {"name": "UP"},
            "subtitle": {"list": [{"subtitle_url": "https://i0.hdslb.com/sub.json"}]},
        }
    }
    html = f"<html><body><script>window.__INITIAL_STATE__={json.dumps(fake_state)};</script></body></html>"
    sub_body = {"body": [{"from": 0, "to": 5, "content": "大家好今天介紹系統架構與實作"}]}

    class Resp:
        def __init__(self, text="", js=None):
            self.status_code = 200
            self.text = text
            self._js = js or {}
            self.url = "https://www.bilibili.com/video/BV1PartBili12"
            self.headers = {}

        def json(self):
            return self._js

    async def fake_get(url, **kwargs):
        return Resp(js=sub_body) if "sub.json" in url else Resp(text=html)

    client = AsyncMock()
    client.get = AsyncMock(side_effect=fake_get)
    client.__aenter__.return_value = client
    client.__aexit__.return_value = None

    provider = _provider()
    with patch("app.parsers.bilibili.public_http_client", return_value=client), \
         patch("app.pipeline.get_primary_provider", return_value=provider):
        item = await run_pipeline("https://www.bilibili.com/video/BV1PartBili12")

    stored = _stored(item["id"])
    assert stored["analysis_status"] == "partial"
    assert "缺畫面" in stored["summary_l1"]


# ── 4. X attached video root causes & transcript.py fixes ─────────────────────


def test_transcribe_file_detects_no_audio_stream_instead_of_ffmpeg_error(monkeypatch, isolated_runtime):
    media = isolated_runtime / "silent.mp4"
    media.write_bytes(b"fake-video-only")
    monkeypatch.setattr(tr, "_download_audio", lambda *_: str(media))
    monkeypatch.setattr(tr, "probe_has_audio_stream", lambda _p: False)
    monkeypatch.setattr(reel, "get_local_whisper_model", lambda language="": object())

    result = tr._transcript_sync("https://video.twimg.com/silent.mp4", {"subtitles": {}, "automatic_captions": {}, "duration": 15})
    assert result.status == "no_speech"
    assert "沒有音軌" in result.reason
    assert "ffmpeg 解不開" not in result.reason


def test_transcribe_file_self_heals_cuda_dll_error_to_cpu_immediately(monkeypatch, isolated_runtime):
    media = isolated_runtime / "speech.mp4"
    media.write_bytes(b"fake-mp4")
    pcm = (b"\x00\x00\x80\x3f") * 16000  # 1s float32
    calls = []

    def fake_transcribe_audio(audio, language="", **opts):
        calls.append(reel._force_cpu_stt)
        if not reel._force_cpu_stt:
            raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")
        return [(0.0, 2.0, "大家好這是系統測試語音")]

    monkeypatch.setattr(reel, "_force_cpu_stt", False)
    monkeypatch.setattr(reel, "get_local_whisper_model", lambda language="": object())
    monkeypatch.setattr(reel, "transcribe_audio", fake_transcribe_audio)
    monkeypatch.setattr(reel, "_unload", lambda: None)
    monkeypatch.setattr(tr, "probe_has_audio_stream", lambda _p: True)
    monkeypatch.setattr(tr.subprocess, "run", lambda *a, **k: Mock(returncode=0, stdout=pcm, stderr=b""))

    segs = tr.transcribe_file(str(media))
    assert segs == [(0.0, 2.0, "大家好這是系統測試語音")]
    assert calls == [False, True]
    assert reel._force_cpu_stt is True


def _mock_fx(monkeypatch, fx):
    class FakeResp:
        status_code = 200

        def json(self):
            return fx

    class FakeClient:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            return FakeResp()

    monkeypatch.setattr(x_posts, "public_http_client", FakeClient)


@pytest.mark.asyncio
async def test_x_post_with_spoken_video_extracts_audio_and_marks_partial_missing_visual(monkeypatch):
    fx = {
        "status": {
            "id": "2135544585808224537",
            "text": "一段介紹自動化流程的公開示範影片，分享給大家參考。",
            "created_at": "Sat Jan 02 09:00:00 +0000 2027",
            "author": {"name": "測試作者", "screen_name": "tester"},
            "replies": 0,
            "media": {
                "videos": [{
                    "url": "https://video.twimg.com/amplify_video/1/vid/avc1/1920x1080/hi.mp4",
                    "thumbnail_url": "https://pbs.twimg.com/t.jpg",
                    "formats": [
                        {"url": "https://video.twimg.com/amplify_video/1/vid/avc1/480x270/lo.mp4", "bitrate": 256000, "container": "mp4"},
                        {"url": "https://video.twimg.com/amplify_video/1/vid/avc1/1920x1080/hi.mp4", "bitrate": 10368000, "container": "mp4"},
                    ],
                }]
            },
        },
        "thread": [],
    }

    _mock_fx(monkeypatch, fx)
    seen_urls = []

    async def fake_get_transcript(url, info=None, **_kw):
        seen_urls.append(url)
        return Transcript("ok", "[00:00] 今天介紹三個重點功能，讓你自動化工作更省力。", "stt", "zh")

    monkeypatch.setattr(tr, "get_transcript", fake_get_transcript)
    provider = _provider()
    with patch("app.pipeline.get_primary_provider", return_value=provider):
        item = await run_pipeline("https://x.com/tester/status/2135544585808224537")

    assert seen_urls  # attempted tweet URL or lower-bitrate video URL
    assert "今天介紹三個重點功能" in item["content_raw"]
    stored = _stored(item["id"])
    assert stored["analysis_status"] == "partial"
    assert "缺" in stored["summary_l1"] and "畫面" in stored["summary_l1"]


@pytest.mark.asyncio
async def test_x_post_with_silent_video_records_explicit_note_and_marks_partial(monkeypatch):
    fx = {
        "status": {
            "id": "2133241475995418694",
            "text": "這是介面操作展示，裡面整合了多種視覺化圖譜與記憶系統。",
            "created_at": "Sat Jan 02 09:00:00 +0000 2027",
            "author": {"name": "作者", "screen_name": "demo"},
            "replies": 0,
            "media": {
                "videos": [{"url": "https://video.twimg.com/amplify_video/2/vid/avc1/1920x1080/a.mp4", "thumbnail_url": ""}]
            },
        },
        "thread": [],
    }

    _mock_fx(monkeypatch, fx)
    monkeypatch.setattr(tr, "get_transcript", AsyncMock(return_value=Transcript("no_speech", reason="影片沒有音軌")))
    provider = _provider()
    with patch("app.pipeline.get_primary_provider", return_value=provider):
        item = await run_pipeline("https://x.com/demo/status/2133241475995418694")

    stored = _stored(item["id"])
    assert "## 影片逐字稿" in stored["content_raw"]
    assert "沒有音軌" in stored["content_raw"]
    assert stored["analysis_status"] == "partial"


@pytest.mark.asyncio
async def test_x_post_with_failed_video_is_retryable_by_refetch(monkeypatch):
    fx = {
        "status": {
            "id": "2133241475995418699",
            "text": "這則貼文有一大段說明文字，並附帶一支需要轉錄的影片內容。",
            "created_at": "Sat Jan 02 09:00:00 +0000 2027",
            "author": {"name": "作者", "screen_name": "demo"},
            "replies": 0,
            "media": {
                "videos": [{"url": "https://video.twimg.com/amplify_video/3/vid/avc1/1920x1080/b.mp4", "thumbnail_url": ""}]
            },
        },
        "thread": [],
    }

    _mock_fx(monkeypatch, fx)
    monkeypatch.setattr(tr, "get_transcript", AsyncMock(return_value=Transcript("failed", reason="音訊沒有下載到：HTTP 403")))
    provider = _provider()
    with patch("app.pipeline.get_primary_provider", return_value=provider):
        item = await run_pipeline("https://x.com/demo/status/2133241475995418699")

    stored = _stored(item["id"])
    assert stored["analysis_status"] == "partial"
    assert "HTTP 403" in stored["content_raw"]

    now = datetime.now(timezone.utc) + timedelta(hours=2)
    ids = [c["id"] for c in refetch.candidates(now)]
    assert item["id"] in ids


# ── 5. Reread tool dry-run, backup before execute, and restore ────────────────


def test_reread_videos_script_dry_run_backup_and_restore(isolated_runtime, capsys):
    from scripts import reread_videos

    fb_id = db.save_item({
        "url": "https://www.facebook.com/share/v/1TestFb001/",
        "source_type": "web",
        "title_l1": "舊 FB 預覽",
        "summary_l1": "只靠 34 字寫的假摘要",
        "content_raw": "34字預覽",
        "analysis_status": "done",
    }, capture="public")
    yt_id = db.save_item({
        "url": "https://www.youtube.com/watch?v=86bbfbOkC_Y",
        "source_type": "youtube",
        "title_l1": "壞直播",
        "summary_l1": f"{FETCH_FAILED_TAG}讀不到影片資訊",
        "content_raw": f"# 壞直播\n\n## 影片逐字稿\n{TRANSCRIPT_MISSING}\n原因：unavailable",
        "analysis_status": "done",
    }, capture="public")
    ok_id = db.save_item({
        "url": "https://example.com/normal-article",
        "source_type": "web",
        "title_l1": "一般文章",
        "summary_l1": "正常文章摘要",
        "content_raw": "文章全文" * 40,
        "analysis_status": "done",
    }, capture="public")

    db_path = str(db.settings.DATABASE_PATH)
    out_dir = isolated_runtime / "reread-backup"

    # Default is dry run: lists targets and mutates nothing.
    rc = reread_videos.main(["--db", db_path])
    assert rc == 0
    stdout = capsys.readouterr().out
    assert fb_id in stdout and yt_id in stdout and ok_id not in stdout
    assert not out_dir.exists()
    assert _stored(fb_id)["source_type"] == "web"

    # Execute backs up first, then updates.
    async def fake_parse(url, **_kw):
        assert (out_dir / "before.jsonl").is_file()
        if "facebook.com" in url:
            return dict(source_type="reel", video_status="partial", video_missing="缺畫面", content_raw="口播逐字稿")
        return dict(source_type="youtube", video_status="failed", content_raw=TRANSCRIPT_MISSING)

    with patch("app.pipeline.parse_url", new=AsyncMock(side_effect=fake_parse)):
        rc = reread_videos.main(["--db", db_path, "--execute", "--out", str(out_dir)])
    assert rc == 0
    assert (out_dir / "before.jsonl").exists()
    backup_rows = [json.loads(ln) for ln in (out_dir / "before.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert {r["id"] for r in backup_rows} == {fb_id, yt_id}
    assert _stored(fb_id)["source_type"] == "reel"
    assert _stored(fb_id)["analysis_status"] == "partial"
    assert _stored(yt_id)["analysis_status"] == "failed"

    # Restore brings back exact pre-change source_type and analysis_status.
    rc = reread_videos.main(["--db", db_path, "--restore", "--out", str(out_dir)])
    assert rc == 0
    assert _stored(fb_id)["source_type"] == "web"
    assert _stored(fb_id)["analysis_status"] == "done"
    assert _stored(yt_id)["analysis_status"] == "done"


def test_public_reread_skips_browser_bridge(monkeypatch):
    from app.parsers import cookie_manager as bridge
    monkeypatch.setattr(bridge, "get_cookie_jar", lambda: pytest.fail("browser bridge called"))
    monkeypatch.setattr(bridge, "sweep_cookie_exports", lambda: pytest.fail("export cleanup called"))
    with bridge.public_only(), bridge.ytdlp_cookie_opts("https://x.com/") as options:
        assert options == {}
        assert not bridge.site_cookies("https://x.com/")


@pytest.mark.asyncio
async def test_x_video_fallback_after_media_download_failure(monkeypatch):
    get = AsyncMock(side_effect=[Transcript("failed", reason="HTTP 403"),
                                 Transcript("ok", "這是有口播的測試影片", "stt")])
    monkeypatch.setattr(tr, "get_transcript", get)
    outcome = await tr.attached_video_transcript("https://video.twimg.com/a.mp4",
                                                fallback_urls=["https://video.twimg.com/b.mp4"])
    assert "有口播" in outcome.section
    assert get.await_count == 2


def test_fx_video_with_only_variants_is_not_lost():
    post = x_posts.from_fxtwitter({"status": {"text": "demo", "media": {"videos": [
        {"formats": [{"container": "mp4", "url": "https://video.twimg.com/a.mp4"}]}
    ]}}})
    assert post and post["videos"] == [("https://video.twimg.com/a.mp4", "")]


@pytest.mark.asyncio
async def test_facebook_inaccessible_share_is_saved_for_retry(monkeypatch):
    from contextlib import nullcontext
    monkeypatch.setattr(reel, "ytdlp_cookie_opts", lambda url: nullcontext({}))
    monkeypatch.setattr(reel, "PublicYoutubeDL", Mock(side_effect=RuntimeError("login required")))
    monkeypatch.setattr(reel, "parse_facebook_page", AsyncMock(return_value={
        "url": "https://www.facebook.com/share/v/locked/",
        "content_raw": "（Facebook 貼文未提供公開文字說明）",
    }))
    provider = _provider()
    with patch("app.pipeline.get_primary_provider", return_value=provider):
        item = await run_pipeline("https://www.facebook.com/share/v/locked/")
    assert item["analysis_status"] == "failed"
    assert "登入" in item["summary_l1"]
    assert TRANSCRIPT_MISSING in item["content_raw"]
    provider.generate_json.assert_not_awaited()


@pytest.mark.asyncio
async def test_truncated_screen_is_partial():
    meta = dict(title="長影片", author="作者", duration=3600, description="", cover_image="")
    said = Transcript("ok", "一段內容完整的逐字稿", "stt")
    notes = screen.section([(30.0, "一張圖表")], "（時間到，只讀到 00:30）")
    with patch("app.pipeline.fetch_youtube_metadata", AsyncMock(return_value=meta)), \
         patch("app.pipeline.get_transcript", AsyncMock(return_value=said)), \
         patch("app.pipeline.screen_notes", AsyncMock(return_value=notes)), \
         patch("app.pipeline.has_video_provider", return_value=False), \
         patch("app.pipeline.get_primary_provider", return_value=_provider()):
        item = await run_pipeline("https://www.youtube.com/watch?v=trunc123456")
    assert item["analysis_status"] == "partial"
    assert "畫面" in item["summary_l1"]

def test_reread_skips_private_rows_and_does_not_restore_over_edits(isolated_runtime, capsys):
    from scripts import reread_videos
    url = "https://www.facebook.com/share/v/"
    for status in ("private", "pending"):
        db.save_item(dict(url=url + status, source_type="web", analysis_status=status), capture="private")
    hidden = db.save_item(dict(url=url + "hidden", source_type="web", analysis_status="done"), capture="private")
    item = db.save_item(dict(url=url + "open", source_type="web", analysis_status="done"), capture="public")
    args = ["--db", str(db.settings.DATABASE_PATH), "--out", str(isolated_runtime / "backup")]
    assert reread_videos.main(args) == 0
    output = capsys.readouterr().out
    assert item in output and hidden not in output and len(output.splitlines()) == 1
    parsed = dict(video_status="partial", video_missing="缺畫面", content_raw="口播內容", source_type="reel")
    with patch("app.pipeline.parse_url", AsyncMock(return_value=parsed)):
        assert reread_videos.main([*args, "--execute"]) == 0
        with pytest.raises(FileExistsError):
            reread_videos.main([*args, "--execute"])
    db.save_item(dict(url=url + "open", source_type="reel", summary_l1="使用者的新編輯"), capture="public")
    with pytest.raises(ValueError, match="紀錄已變更"):
        reread_videos.main([*args, "--restore"])
    assert _stored(item)["summary_l1"] == "使用者的新編輯"


@pytest.mark.asyncio
async def test_reread_accepts_complete_reel(monkeypatch, isolated_runtime):
    from scripts import reread_videos
    _fake_reel_env(monkeypatch, isolated_runtime, info={"title": "有聲有畫", "duration": 20},
                   tile_ok=True, audio_ok=True, vision_text="三個步驟", audio_text="逐步說明怎麼操作")
    result = await reread_videos._read({"url": "https://www.facebook.com/share/v/sample/", "source_type": "web"})
    assert result["analysis_status"] == "done"
    assert result["source_type"] == "reel"


def test_worker_distinguishes_empty_stream_from_bad_audio(monkeypatch):
    from app.local_ai import stt_worker
    proc = Mock(returncode=1, stderr=b"Output file does not contain any stream", stdout=b"")
    monkeypatch.setattr(stt_worker.subprocess, "run", lambda *args, **kwargs: proc)
    assert stt_worker._decode_audio_ffmpeg_f32("silent.mp4").size == 0
    proc.stderr = b"Invalid data found when processing input"
    with pytest.raises(RuntimeError, match="Invalid data"):
        stt_worker._decode_audio_ffmpeg_f32("broken.mp4")
