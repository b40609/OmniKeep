"""Default-Private privacy classifier (R1 + K4–K6), privacy floor (R2 + K2), and cloud payload allowlist (B1).

R1/K4/K5/K6 invariants strictly enforced:
- Default PRIVATE: any exception, missing field, unlabeled legacy item, or unverified state returns PRIVATE
  with a machine-readable `reason_code`.
- URL rules (userinfo, PSL ICANN, private suffix blacklist, share-link hosts, sensitive query keys,
  high-entropy tokens in path/fragment AND query values) apply to EVERY redirect hop and final URL (K4).
- Every connected hop peer IP (and local DNS A/AAAA pre-check for yt-dlp/proxy/browser fetchers, K5)
  unwraps IPv4-mapped IPv6 (`::ffff:0:0/96`), NAT64 (`64:ff9b::/96`), 6to4 (`2002::/16`), and Teredo,
  and must satisfy `ipaddress.ip_address(ip).is_global is True` (blocks Tailscale 100.64.0.0/10,
  RFC1918, loopback, link-local, ULA).
- Ask Brain multi-turn tainting persists in cross-process `runtime_cache.sqlite` (`session_taints`, K6).
"""
from __future__ import annotations

import importlib
import ipaddress
import re
import socket
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.local_ai.config import is_testing
from app.local_ai.state_store import run_cache_tx

# Explicitly blocked private/internal/mesh suffixes (R1)
PRIVATE_HOST_SUFFIXES = (
    ".local",
    ".lan",
    ".internal",
    ".home.arpa",
    ".corp",
    ".intranet",
    ".localhost",
    ".ts.net",
    ".tailscale.net",
    ".localdomain",
)

# Strict IANA ICANN public TLD fallback table (used when `publicsuffixlist` is absent; never accepts unknown TLDs)
_KNOWN_ICANN_TLDS = frozenset({
    "com", "org", "net", "edu", "gov", "mil", "int", "io", "ai", "dev", "app", "co", "me", "tv",
    "info", "biz", "xyz", "tech", "cloud", "site", "online", "blog", "news", "gg", "sh", "so",
    "to", "cc", "fm", "ly", "be", "de", "uk", "fr", "jp", "kr", "tw", "cn", "hk", "sg", "au",
    "ca", "us", "eu", "nl", "ch", "se", "no", "fi", "dk", "es", "it", "pt", "br", "in", "il",
    "pl", "cz", "at", "ie", "nz", "id", "vn", "th", "my", "ph", "ru", "ua", "is",
    "run", "page", "link", "tools", "codes", "design", "studio", "media", "press", "pub", "wiki",
    "academy", "science", "research", "systems", "software", "network", "digital", "world",
})

# Share-link / private-document hosts data table (B1 condition 4)
SHARE_LINK_HOSTS = frozenset({
    "docs.google.com",
    "drive.google.com",
    "mail.google.com",
    "sheets.google.com",
    "slides.google.com",
    "dropbox.com",
    "www.dropbox.com",
    "dl.dropboxusercontent.com",
    "1drv.ms",
    "onedrive.live.com",
    "box.com",
    "app.box.com",
    "figma.com",
    "www.figma.com",
    "notion.so",
    "www.notion.so",
    "airtable.com",
    "slack.com",
    "discord.com",
})
_SHARE_LINK_SUFFIXES = (".sharepoint.com", ".my.salesforce.com", ".atlassian.net", ".internal.app")

# Full sensitive query-key substring table (R1: case-insensitive substring match)
SENSITIVE_QUERY_SUBSTRINGS = (
    "token",
    "key",
    "sig",
    "signature",
    "auth",
    "session",
    "sid",
    "code",
    "secret",
    "pass",
    "pwd",
    "passcode",
    "password",
    "jwt",
    "access_token",
    "id_token",
    "otp",
    "state",
    "x-amz-",
    "x-goog-",
)

# High-entropy token detectors for path & fragment (R1)
_RE_HEX_TOKEN = re.compile(r"(?:^|[^0-9a-fA-F])([0-9a-fA-F]{32,})(?:$|[^0-9a-fA-F])")
_RE_B64URL_CANDIDATE = re.compile(r"[A-Za-z0-9_-]{22,}")

# Tracking query params stripped when constructing cloud-safe canonical URLs
_TRACKING_PARAMS = frozenset({
    "si", "fbclid", "gclid", "igshid", "mc_cid", "mc_eid", "ref", "ref_src", "s", "t",
})

_psl_instance: Any = None
_psl_checked = False


def _get_psl() -> Any:
    global _psl_instance, _psl_checked
    if not _psl_checked:
        _psl_checked = True
        try:
            psl_mod = importlib.import_module("publicsuffixlist")
            _psl_instance = psl_mod.PublicSuffixList(accept_unknown=False, only_icann=True)
        except Exception:  # noqa: BLE001
            _psl_instance = None
    return _psl_instance


_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")


@dataclass(frozen=True)
class PrivacyDecision:
    classification: str  # "PRIVATE" | "PUBLIC_ELIGIBLE"
    reason: str
    reason_code: str = ""

    @property
    def is_private(self) -> bool:
        return self.classification != "PUBLIC_ELIGIBLE"


def is_strict_global_ip(ip_str: str) -> bool:
    """True ONLY when IP (unwrapping IPv4-mapped, NAT64, 6to4, Teredo) satisfies `is_global` (R1 + K4).

    Explicitly rejects RFC1918, loopback, link-local, ULA, and CGNAT/Tailscale 100.64.0.0/10.
    """
    try:
        addr = ipaddress.ip_address((ip_str or "").strip().strip("[]"))
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return bool(addr.ipv4_mapped.is_global)
        if addr.sixtofour is not None:
            return bool(addr.sixtofour.is_global)
        if addr in _NAT64_WELL_KNOWN or addr in _NAT64_LOCAL:
            embedded_v4 = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
            return bool(embedded_v4.is_global)
        if addr.teredo is not None:
            srv, cli = addr.teredo
            return bool(srv.is_global and cli.is_global)
    return bool(addr.is_global)


def _is_public_icann_hostname(host: str) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    if not h or "." not in h:
        return False
    if any(h.endswith(suffix) for suffix in PRIVATE_HOST_SUFFIXES):
        return False
    # Raw IP literal?
    try:
        ipaddress.ip_address(h.strip("[]"))
        return is_strict_global_ip(h)
    except ValueError:
        pass
    labels = h.split(".")
    if len(labels) < 2 or any(not lb for lb in labels):
        return False
    psl = _get_psl()
    if psl is not None:
        pub = psl.publicsuffix(h, accept_unknown=False)
        if not pub or pub == h:
            return False
        return True
    # Strict fallback: only explicitly known ICANN TLDs (never accepts unknown TLDs like `.corp`)
    return labels[-1] in _KNOWN_ICANN_TLDS


def _is_share_link_host(host: str) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    if h in SHARE_LINK_HOSTS:
        return True
    return any(h.endswith(suffix) for suffix in _SHARE_LINK_SUFFIXES)


def _looks_like_high_entropy_token(text: str) -> bool:
    """Detect >=32 hex tokens (secret gists/hashes) or >=22 mixed-case+digit base64url tokens (R1)."""
    if not text:
        return False
    if _RE_HEX_TOKEN.search(text):
        return True
    for m in _RE_B64URL_CANDIDATE.finditer(text):
        seg = m.group(0)
        has_upper = any("A" <= ch <= "Z" for ch in seg)
        has_lower = any("a" <= ch <= "z" for ch in seg)
        has_digit = any("0" <= ch <= "9" for ch in seg)
        if has_upper and has_lower and has_digit:
            return True
    return False


def _has_secret_path_or_fragment(path: str, fragment: str) -> Optional[Tuple[str, str]]:
    if fragment and _looks_like_high_entropy_token(fragment):
        return "high_entropy_fragment", "網址 fragment 包含高熵存取金鑰或秘密識別碼"
    for seg in (path or "").split("/"):
        seg = seg.strip()
        if not seg:
            continue
        if _looks_like_high_entropy_token(seg):
            return "high_entropy_path", "網址路徑區段包含高熵存取金鑰或秘密識別碼"
    return None


def _matches_sensitive_query_key(key: str) -> bool:
    kl = (key or "").strip().lower()
    return any(sub in kl for sub in SENSITIVE_QUERY_SUBSTRINGS)


def _check_single_url_hop(raw_url: str) -> Optional[PrivacyDecision]:
    """Validate one URL hop against R1 + K4 rules (userinfo, PSL, share-link, query key & value, path, fragment)."""
    parsed = urlsplit((raw_url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return PrivacyDecision("PRIVATE", "非 http/https 公開網址", "non_http_scheme")
    if parsed.username is not None or parsed.password is not None:
        return PrivacyDecision("PRIVATE", "網址包含認證 userinfo", "url_userinfo")

    host = parsed.hostname.lower()
    if not _is_public_icann_hostname(host):
        return PrivacyDecision("PRIVATE", f"主機非公開 ICANN 網域或屬內網位址（{host}）", "non_public_host")
    if _is_share_link_host(host):
        return PrivacyDecision("PRIVATE", f"主機屬於私人分享連結服務（{host}）", "share_link_host")

    for k, v in parse_qsl(parsed.query, keep_blank_values=True):
        if _matches_sensitive_query_key(k):
            return PrivacyDecision("PRIVATE", f"網址查詢參數包含敏感鍵（{k}）", "sensitive_query_key")
        if v and _looks_like_high_entropy_token(v):
            return PrivacyDecision("PRIVATE", f"網址查詢參數值包含高熵存取金鑰（{k}）", "high_entropy_query_value")

    secret = _has_secret_path_or_fragment(parsed.path, parsed.fragment)
    if secret is not None:
        code, msg = secret
        return PrivacyDecision("PRIVATE", msg, code)
    return None


def verify_hostname_dns_global(
    url: str,
    *,
    resolver: Optional[Callable[[str], Sequence[str]]] = None,
) -> Tuple[bool, List[str], str]:
    """Local DNS A/AAAA pre-check for fetchers without peer IP visibility (yt-dlp / proxy / browser, K5)."""
    parsed = urlsplit((url or "").strip())
    host = (parsed.hostname or "").strip().strip("[]")
    if not host:
        return False, [], "dns_missing_host"
    try:
        ipaddress.ip_address(host)
        return (is_strict_global_ip(host), [host], "ok" if is_strict_global_ip(host) else "non_global_ip_literal")
    except ValueError:
        pass
    ips: List[str] = []
    if resolver is not None:
        try:
            ips = [str(x).strip() for x in resolver(host) if str(x).strip()]
        except Exception:  # noqa: BLE001
            return False, [], "dns_resolution_failed"
    else:
        if is_testing():
            return False, [], "dns_disabled_in_tests"
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            ips = sorted({str(info[4][0]) for info in infos if info and info[4]})
        except OSError:
            return False, [], "dns_resolution_failed"
    if not ips:
        return False, [], "dns_no_records"
    for ip in ips:
        if not is_strict_global_ip(ip):
            return False, ips, "dns_non_global_ip"
    return True, ips, "ok"


def enforce_phase1_privacy_floor(
    *,
    is_brain: bool = False,
    source_type: str = "",
    is_upload: bool = False,
    user_note: str = "",
    explicitly_private: bool = False,
) -> PrivacyDecision:
    """Mandatory privacy floor (R2 + K2): locks Ask Brain, uploads/snippets, and items with user_note to local."""
    if explicitly_private:
        return PrivacyDecision("PRIVATE", "已標記為私密內容", "explicitly_private")
    if is_brain:
        return PrivacyDecision("PRIVATE", "隱私地板：Ask Brain 預設鎖定本機", "floor_brain")
    st = (source_type or "").strip().lower()
    if is_upload or st in ("snippet", "note", "upload", "screenshot", "file", "pdf_upload"):
        return PrivacyDecision("PRIVATE", f"隱私地板：上傳／隨手筆記（{st or 'upload'}）鎖定本機", "floor_upload_or_snippet")
    if (user_note or "").strip():
        return PrivacyDecision("PRIVATE", "隱私地板：包含個人備註之收藏鎖定本機", "floor_user_note")
    return PrivacyDecision("PUBLIC_ELIGIBLE", "通過隱私地板（仍須經完整公開證明始可進精銳雲端）", "floor_passed")


def classify_url_before_fetch(
    url: str,
    *,
    redirect_urls: Sequence[str] = (),
    source_type: str = "",
    is_upload: bool = False,
    user_note: str = "",
    resolve_dns: bool = False,
    resolver: Optional[Callable[[str], Sequence[str]]] = None,
    explicitly_private: bool = False,
    locked_private: bool = False,
) -> PrivacyDecision:
    """K5 pre-fetch gate: verify URL eligibility BEFORE handing the URL to any third-party fetcher/reader."""
    if locked_private or explicitly_private:
        return PrivacyDecision("PRIVATE", "已標記或鎖定為私密內容", "locked_private")
    if (user_note or "").strip():
        return PrivacyDecision("PRIVATE", "包含個人備註，不送交第三方雲端服務", "has_user_note")
    st = (source_type or "").strip().lower()
    if is_upload or st in ("snippet", "note", "upload", "screenshot", "file", "pdf_upload"):
        return PrivacyDecision("PRIVATE", f"來源類型屬於個人筆記或上傳檔（{st or 'upload'}）", "upload_or_snippet")
    hops = [u for u in [url, *list(redirect_urls or ())] if (u or "").strip()]
    if not hops:
        return PrivacyDecision("PRIVATE", "無公開來源網址", "missing_url")
    for hop in hops:
        fail = _check_single_url_hop(hop)
        if fail is not None:
            return fail
        if resolve_dns:
            ok, _, code = verify_hostname_dns_global(hop, resolver=resolver)
            if not ok:
                return PrivacyDecision("PRIVATE", f"本機 DNS 解析未通過公網驗證（{code}）", code)
    return PrivacyDecision("PUBLIC_ELIGIBLE", "通過抓取前公開網址安全驗證", "pre_fetch_ok")


def classify_privacy(
    *,
    url: str = "",
    redirect_urls: Sequence[str] = (),
    source_type: str = "",
    is_upload: bool = False,
    user_note: str = "",
    anonymous_fetch_ok: bool = False,
    used_cookies_or_auth: bool = False,
    hop_peer_ips: Sequence[str] = (),
    resolved_ips: Sequence[str] = (),
    require_dns_check: bool = False,
    dns_resolver: Optional[Callable[[str], Sequence[str]]] = None,
    youtube_availability: Optional[str] = None,
    explicitly_private: bool = False,
    locked_private: bool = False,
) -> PrivacyDecision:
    """Default-Private 7-condition classifier (B1 + R1 + K4 + K5).

    Returns PUBLIC_ELIGIBLE ONLY when all affirmative proofs succeed across every redirect hop.
    """
    try:
        # Condition 7: Irreversible PRIVATE lock or explicit private mark
        if locked_private or explicitly_private:
            return PrivacyDecision("PRIVATE", "已標記或鎖定為私密內容", "locked_private")

        if (user_note or "").strip():
            return PrivacyDecision("PRIVATE", "收藏包含使用者個人備註，鎖定本機", "has_user_note")

        # Condition 6: Uploads, screenshots, snippets, personal notes
        st = (source_type or "").strip().lower()
        if is_upload or st in ("snippet", "note", "upload", "screenshot", "file", "pdf_upload"):
            return PrivacyDecision("PRIVATE", f"來源類型屬於個人筆記或上傳檔（{st or 'upload'}）", "upload_or_snippet")

        raw_url = (url or "").strip()
        if not raw_url:
            return PrivacyDecision("PRIVATE", "無公開來源網址", "missing_url")

        # Conditions 1, 2 (host), 3 (query key+value, path, fragment), 4 (share-link): check EVERY hop (K4)
        all_hops = [raw_url] + [u.strip() for u in (redirect_urls or ()) if (u or "").strip()]
        for hop in all_hops:
            fail = _check_single_url_hop(hop)
            if fail is not None:
                return fail

        # Condition 2 (IP): every connected hop peer IP & resolved IP must be strictly global (R1 + K4 + K5)
        all_ips = list(hop_peer_ips or ()) + list(resolved_ips or ())
        if all_ips:
            for ip in all_ips:
                if not is_strict_global_ip(ip):
                    return PrivacyDecision("PRIVATE", f"連線節點解析到非公網 IP（{ip}）", "non_global_peer_ip")
        elif require_dns_check:
            for hop in all_hops:
                ok, _, code = verify_hostname_dns_global(hop, resolver=dns_resolver)
                if not ok:
                    return PrivacyDecision("PRIVATE", f"無法取得 peer IP 且本機 DNS 未通過公網驗證（{code}）", code)

        # Condition 5: Anonymous 2xx fetch (no cookies/auth); YouTube must be public (K5)
        if used_cookies_or_auth:
            return PrivacyDecision("PRIVATE", "抓取時使用了 cookie 或認證標頭", "used_cookies_or_auth")
        if not anonymous_fetch_ok:
            return PrivacyDecision("PRIVATE", "尚未通過匿名公開 2xx 抓取驗證", "unverified_anonymous_fetch")

        for hop in all_hops:
            host = (urlsplit(hop).hostname or "").lower()
            if host in ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"):
                if (youtube_availability or "").strip().lower() != "public":
                    return PrivacyDecision(
                        "PRIVATE",
                        f"YouTube 影片非公開（availability={youtube_availability!r}）",
                        "youtube_not_public",
                    )

        return PrivacyDecision("PUBLIC_ELIGIBLE", "通過全部 7 項公開內容驗證", "public_eligible")
    except Exception:  # noqa: BLE001 - B1 mandates any exception defaults to PRIVATE
        return PrivacyDecision("PRIVATE", "隱私分類過程發生例外，安全退回私密", "classifier_exception")


# ── K6: Cross-process persistent session tainting & Telegram conversation boundary ──


def mark_session_tainted(
    session_id: str,
    reason: str = "private_context",
    *,
    db_path: Optional[Path] = None,
) -> None:
    """Persist `session_tainted = 1` in shared `runtime_cache.sqlite` across processes & restarts (K6)."""
    sid = (session_id or "").strip()
    if not sid:
        return
    now = time.time()

    def _op(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO session_taints (session_id, tainted, reason, updated_at) "
            "VALUES (?, 1, ?, ?) ON CONFLICT(session_id) DO UPDATE SET "
            "tainted=1, reason=excluded.reason, updated_at=excluded.updated_at",
            (sid, (reason or "")[:200], now),
        )

    run_cache_tx(_op, path=db_path)


def is_session_tainted(session_id: str, *, db_path: Optional[Path] = None) -> bool:
    sid = (session_id or "").strip()
    if not sid:
        return False

    def _op(conn: sqlite3.Connection) -> bool:
        row = conn.execute(
            "SELECT tainted FROM session_taints WHERE session_id = ?",
            (sid,),
        ).fetchone()
        return bool(row and int(row["tainted"]) == 1)

    return run_cache_tx(_op, path=db_path)


def telegram_session_id(
    chat_id: int | str,
    *,
    now: Optional[float] = None,
    last_msg_at: Optional[float] = None,
    reset_epoch: int = 0,
    timeout_s: float = 1800.0,
) -> str:
    """Define explicit conversation boundary for Telegram chats (K6)."""
    ts = time.time() if now is None else float(now)
    window = int(ts // max(60.0, timeout_s))
    if last_msg_at is not None and (ts - last_msg_at) <= timeout_s:
        window = int(last_msg_at // max(60.0, timeout_s))
    return f"tg:{chat_id}:ep{int(reset_epoch)}:w{window}"


def sanitize_cloud_url(url: str) -> str:
    """Strip `#fragment` and tracking query parameters before sending a verified public URL to cloud (R1)."""
    parsed = urlsplit((url or "").strip())
    kept = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS
    ]
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(kept, doseq=True), ""))


def build_cloud_safe_fields(
    *,
    url: str,
    title: str = "",
    author: str = "",
    published_date: str = "",
    content: str = "",
) -> Dict[str, str]:
    """Strict cloud payload allowlist (B1): NEVER accepts user_note, chat_id, or interest_profile."""
    return {
        "url": sanitize_cloud_url(url),
        "title": (title or "").strip(),
        "author": (author or "").strip(),
        "published_date": (published_date or "").strip(),
        "content": (content or "").strip(),
    }


def can_brain_use_cloud(
    items: Iterable[Dict[str, Any]],
    *,
    brain_cloud_allowed: bool = False,
    session_tainted: bool = False,
    session_id: Optional[str] = None,
    history: Optional[Sequence[Dict[str, Any]]] = None,
    min_public_citations: int = 3,
    db_path: Optional[Path] = None,
) -> PrivacyDecision:
    """Ask Brain privacy floor with cross-process persistent multi-turn session taint propagation (B1 + R1 + K3 + K6)."""
    if session_id and is_session_tainted(session_id, db_path=db_path):
        return PrivacyDecision("PRIVATE", "對話先前輪次已引用私密內容（持久化記憶），整段會話鎖定本機", "session_tainted_db")
    if session_tainted:
        if session_id:
            mark_session_tainted(session_id, "session_tainted_arg", db_path=db_path)
        return PrivacyDecision("PRIVATE", "對話先前輪次已引用私密內容，整段會話鎖定本機", "session_tainted")
    if history:
        for turn in history:
            if turn.get("private") or turn.get("tainted"):
                if session_id:
                    mark_session_tainted(session_id, "history_private", db_path=db_path)
                return PrivacyDecision("PRIVATE", "歷史輪次包含私密標記，整段會話鎖定本機", "history_private")
        if any("public_verified" not in turn or not turn.get("public_verified") for turn in history):
            if session_id:
                mark_session_tainted(session_id, "history_unverified", db_path=db_path)
            return PrivacyDecision("PRIVATE", "歷史輪次未經驗證皆為公開內容，安全鎖定本機", "history_unverified")

    item_list = list(items)
    # Inspect items even when brain_cloud_allowed is False so private items permanently taint the session (K6)
    for item in item_list:
        if (item.get("user_note") or "").strip():
            if session_id:
                mark_session_tainted(session_id, "item_user_note", db_path=db_path)
            return PrivacyDecision("PRIVATE", "檢索引用包含使用者個人備註，強制鎖定本機", "item_user_note")
        # Legacy items without explicit public/private tag default to PRIVATE (K6)
        if not bool(item.get("public_verified", False)):
            if session_id:
                mark_session_tainted(session_id, "legacy_unlabeled_item", db_path=db_path)
            return PrivacyDecision("PRIVATE", "舊資料或未標記公開性之引用預設視為私密，鎖定本機", "legacy_unlabeled_item")
        dec = classify_privacy(
            url=str(item.get("url") or ""),
            redirect_urls=item.get("redirect_urls") or (),
            source_type=str(item.get("source_type") or ""),
            is_upload=bool(item.get("is_upload", False)),
            user_note=str(item.get("user_note") or ""),
            anonymous_fetch_ok=bool(item.get("public_verified", False)),
            youtube_availability=item.get("youtube_availability"),
            locked_private=bool(item.get("privacy_locked", False)),
        )
        if dec.is_private:
            if session_id:
                mark_session_tainted(session_id, dec.reason_code or "item_private", db_path=db_path)
            return PrivacyDecision("PRIVATE", f"檢索引用包含非公開項目（{dec.reason}）", dec.reason_code or "item_private")

    if not brain_cloud_allowed:
        return PrivacyDecision("PRIVATE", "Ask Brain 預設僅限本機模型（未開啟允許雲端設定）", "brain_cloud_disabled")
    if not item_list:
        return PrivacyDecision("PRIVATE", "無可驗證公開性之引用文獻", "brain_no_citations")
    if len(item_list) < max(1, int(min_public_citations)):
        return PrivacyDecision(
            "PRIVATE",
            f"公開引用數（{len(item_list)}）未達精銳上雲門檻（>= {min_public_citations} 篇），留在本機處理",
            "brain_insufficient_citations",
        )
    return PrivacyDecision("PUBLIC_ELIGIBLE", "Ask Brain 已開啟允許雲端且全部引用與歷史皆已驗證公開", "brain_public_eligible")
