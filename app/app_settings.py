"""Settings the owner edits in the app instead of .env.

Precedence for every key listed in SPECS:
    value saved in the app  >  .env / environment  >  built-in default

Values live in the `app_settings` table; credentials are encrypted with
app.secret_box and are never returned to the browser (only "configured" and
the last four characters). Saving applies the value to the running process at
once. Bootstrap settings stay in .env: HOST, PORT and the paths are needed
before the database opens, and API_KEY is the login that protects this very
settings page.
"""
import logging
import re
import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import urlsplit

from app import secret_box
from app.config import Settings, settings
from app.database import get_db_connection

logger = logging.getLogger("omnikeep.app_settings")

META_FINGERPRINT = "_meta.secret_key_fingerprint"
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class SettingsError(ValueError):
    def __init__(self, errors: Dict[str, str]):
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))
        self.errors = errors


def _vapid_subject(value: str) -> Optional[str]:
    if value and not (value.startswith("mailto:") or value.startswith("https://")):
        return "請填 mailto: 開頭的信箱，或 https:// 開頭的網址"
    return None


@dataclass(frozen=True)
class Spec:
    key: str
    group: str
    label: str
    kind: str  # text | url | secret | int | float | bool | choice | ids
    attr: str = ""  # Settings attribute, when it differs from the key
    help: str = ""
    choices: Tuple[Tuple[str, str], ...] = ()
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    multi: bool = False  # a secret holding several comma-separated keys
    numeric_ids: bool = False
    optional: bool = False  # a url that may be left empty (switches that service off)
    hook: str = ""  # llm | limiter | telegram: what must be rebuilt after a change
    check: Optional[Callable[[Any], Optional[str]]] = None
    generated: bool = False  # created by OmniKeep itself (app/vapid.py), never typed in the form

    @property
    def field(self) -> str:
        return self.attr or self.key

    @property
    def secret(self) -> bool:
        return self.kind == "secret"


GROUPS: Tuple[Tuple[str, str], ...] = (
    ("ai", "AI"),
    ("brain", "提問"),
    ("profile", "個人化"),
    ("telegram", "Telegram"),
    ("line", "LINE"),
    ("github", "GitHub"),
    ("backup", "備份"),
    ("push", "推播"),
    ("labs", "實驗功能"),
    ("system", "系統"),  # stays the last group
)

SPECS: Tuple[Spec, ...] = (
    Spec("PRIMARY_LLM_PROVIDER", "ai", "主要服務商", "choice", hook="llm",
         choices=(("openai_compatible", "OpenAI 相容（OpenAI、DeepSeek、Groq、OpenRouter、Ollama…）"),
                  ("gemini", "Google Gemini"))),
    Spec("OPENAI_BASE_URL", "ai", "API 位址", "url", hook="llm",
         help="OpenAI 相容服務的 /v1 位址。更換位址時要一併重新輸入 API 金鑰。"),
    Spec("OPENAI_API_KEY", "ai", "API 金鑰", "secret", hook="llm",
         help="分析與語意搜尋都用這把金鑰。"),
    Spec("PRIMARY_MODEL", "ai", "分析模型", "text", hook="llm"),
    Spec("EMBEDDING_MODEL", "ai", "向量模型", "text",
         help="語意搜尋用，先交給本機 Ollama 計算；Ollama 連不上時改用上面的 OpenAI 相容服務"
              "（embeddinggemma-2 會改送 text-embedding-3-small）。更換後，既有向量要重建才查得到。"),
    Spec("OLLAMA_BASE_URL", "ai", "本機 Ollama 位址（向量）", "url", optional=True,
         help="例如 http://127.0.0.1:11434。留空表示不用 Ollama 算向量。"),
    Spec("GEMINI_API_KEYS", "ai", "Gemini API 金鑰", "secret", attr="GEMINI_API_KEYS_RAW",
         multi=True, hook="llm", help="多把金鑰用逗號分隔，會輪流使用。影片解析也會用到。"),
    Spec("GEMINI_MODEL", "ai", "Gemini 模型", "text", hook="llm"),
    Spec("LLM_MIN_REQUEST_INTERVAL", "ai", "請求最小間隔（秒）", "float", minimum=0.05, maximum=60,
         hook="limiter", help="兩次 AI 請求之間至少等待的秒數；遇到 429 會自動放慢。"),
    Spec("LLM_MAX_CONCURRENCY", "ai", "同時請求數", "int", minimum=1, maximum=16, hook="limiter"),

    Spec("BRAIN_PROVIDER", "brain", "回答來源", "choice",
         choices=(("ollama", "本機 Ollama，失敗時改用主要服務商"),
                  ("strata", "Strata（Ollama 相容），失敗時改用主要服務商"),
                  ("cloud", "直接用主要服務商"))),
    Spec("BRAIN_BASE_URL", "brain", "Ollama 位址", "url", help="例如 http://127.0.0.1:11434"),
    Spec("BRAIN_MODEL", "brain", "本機模型", "text", help="要先在 Ollama 下載，例如 ollama pull qwen3:8b"),
    Spec("BRAIN_MAX_CITATIONS", "brain", "引用筆數上限", "int", minimum=1, maximum=20),
    Spec("BRAIN_NUM_CTX", "brain", "本機模型上下文長度（token）", "int", minimum=2048, maximum=131072,
         help="傳給 Ollama 的 num_ctx。太小會截掉引用的文獻；越大越吃顯示卡記憶體。"),

    Spec("MCP_ALLOW_PRIVATE", "profile", "允許 MCP 助理讀取私密收藏", "bool",
         help="新庫預設關閉，開啟會讓助理讀取私密收藏，包含唯讀 SQL。升級前已有收藏的庫沿用原本的讀取權限。"),
    Spec("PROTECT_CLOUD_INPUTS", "profile", "雲端分析隱藏背景和硬體", "bool",
         help="關閉後，背景和硬體可能會交給你設定的 AI。新庫預設不外送登入或來源不明的收藏。升級前已有收藏的庫沿用原本的 AI 用法。"),
    Spec("USER_BACKGROUND", "profile", "使用者背景", "text",
         help="給 AI 分析參考的身分、專長與手上的專案，例如「資料工程師，在做個人記帳 App」。"
              "工程與工具類內容的「我可以怎麼用」會貼合這個背景；留空就只寫一般用法。"),
    Spec("LOCAL_HARDWARE", "profile", "本機硬體", "text",
         help="例如「8 核心處理器、12 GB 顯示卡」。分析 AI 模型時會評估能否在這台機器上跑；"
              "留空就只寫 8、16、24 GB 顯存各能不能跑。"),
    Spec("ANALYSIS_DEPTH", "profile", "分析深度", "choice",
         choices=(("standard", "標準"),
                  ("concise", "重點摘要：深度分析只留開頭一句、3 件最重要的事與 1 條用法"),
                  ("technical", "技術細節：完整列出架構、規格與限制"),
                  ("actionable", "含落地建議：「我可以怎麼用」寫 3 條，附做法與確認方式")),
         help="只影響之後的新分析；已分析過的內容不會重跑。"),

    Spec("TELEGRAM_BOT_TOKEN", "telegram", "機器人權杖", "secret", hook="telegram",
         help="在 Telegram 向 @BotFather 建立機器人後取得。儲存後機器人立即重新連線。"),
    Spec("TELEGRAM_ALLOWED_USER_IDS", "telegram", "已綁定的帳號", "ids",
         attr="TELEGRAM_ALLOWED_USER_IDS_RAW", numeric_ids=True,
         help="用配對連結新增；移除後立即失去存取權。"),

    Spec("LINE_CHANNEL_SECRET", "line", "Channel Secret", "secret"),
    Spec("LINE_CHANNEL_ACCESS_TOKEN", "line", "Channel Access Token", "secret"),
    Spec("LINE_ALLOWED_USER_IDS", "line", "允許的 LINE User ID", "ids", attr="LINE_ALLOWED_USER_IDS_RAW",
         help="多個用逗號分隔。"),

    Spec("GITHUB_TOKEN", "github", "GitHub Token", "secret",
         help="探索讀取 GitHub 來源時使用，可提高 API 額度。不需要任何寫入權限。"),

    Spec("BACKUP_SINK", "backup", "備份方式", "choice",
         choices=(("local", "只存本機"), ("rclone", "本機＋rclone 雲端"), ("git", "本機＋git repo"), ("off", "關閉"))),
    Spec("BACKUP_HOUR", "backup", "每日備份時間（點）", "int", minimum=0, maximum=23),
    Spec("BACKUP_KEEP", "backup", "本機保留份數", "int", minimum=1, maximum=365),
    Spec("BACKUP_RCLONE_REMOTE", "backup", "rclone 遠端", "text", help="例如 gdrive:OmniKeep"),
    Spec("BACKUP_GIT_REPO_DIR", "backup", "git repo 資料夾", "text", help="私人 repo 的本機 clone 路徑"),

    Spec("VAPID_SUBJECT", "push", "推播聯絡資訊", "text", check=_vapid_subject,
         help="mailto: 信箱或 https 網址，推播服務商用來聯絡你。留空則用專案網址。"),
    # A pair: both are written together by app/vapid.py and applied only together.
    Spec("VAPID_PUBLIC_KEY", "push", "推播公鑰", "text", generated=True),
    Spec("VAPID_PRIVATE_KEY", "push", "推播私鑰", "secret", generated=True),

    # Read on every /api/session/local-auth request, so a change applies at once.
    Spec("LOCAL_AUTO_LOGIN", "system", "這台電腦免登入", "bool",
         help="開啟時，在執行 OmniKeep 的這台電腦上用瀏覽器打開，不必輸入存取金鑰就能進主畫面。"
              "手機、其他電腦，以及經由 Tailscale 或反向代理連進來的裝置，一律要輸入存取金鑰或配對碼。"),
    Spec("OMNIKIT_REPO_PATH", "system", "OmniKit 本機路徑", "text",
         help="選填：指定本機 OmniKit 倉庫資料夾，用於背景 L0/L1 工具評估；留空會自動偵測，找不到則改用輕量本機評估。"),

    # Whether a feature that is still being worked on shows in the app, on every device.
    # Display and API access: nothing in the background reads these (the radar has its own toggle).
    Spec("EXPERIMENT_RADAR", "labs", "探索", "bool",
         help="在側欄顯示探索。只決定介面上看不看得到；背景檢查由探索自己的啟用開關決定。"),
    Spec("EXPERIMENT_WATCH", "labs", "專案監看", "bool",
         help="在側欄顯示專案監看。關閉時停用監看 API；已加入的專案仍會和探索找到的內容比對。"),
    Spec("EXPERIMENT_DAILY_REVIEW", "labs", "每日回顧", "bool",
         help="在側欄顯示每日回顧。它沒有背景工作。"),
    Spec("EXPERIMENT_EVAL", "labs", "待決評估", "bool",
         help="在手機底部列與側欄顯示「待決」，收藏選單也多一項「送去評估」。關閉時停用評估 API，"
              "agent 已送來的評估仍會完成。"),
)

SPEC_BY_KEY: Dict[str, Spec] = {spec.key: spec for spec in SPECS}
GENERATED_KEYS = frozenset(spec.key for spec in SPECS if spec.generated)
MASTER_KEY_AUDIT = "_secret_key"  # audit rows about the master key itself

_lock = threading.RLock()
_baseline: Dict[str, Any] = {}  # Settings field -> its .env/default value while overridden
_undecryptable: Set[str] = set()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Value conversion ────────────────────────────────────────────

def _text(spec: Spec, raw: Any, limit: int) -> str:
    if not isinstance(raw, str):
        raise ValueError("必須是文字")
    value = raw.strip()
    if _CONTROL.search(value):
        raise ValueError("不能包含換行或控制字元")
    if len(value) > limit:
        raise ValueError(f"太長（上限 {limit} 字元）")
    return value


def normalize(spec: Spec, raw: Any) -> Any:
    """Validate input from the browser; returns the typed value for Settings."""
    kind = spec.kind
    if kind == "secret":
        value = _text(spec, raw, 4000)
        if spec.multi:
            value = ",".join(part.strip() for part in value.split(",") if part.strip())
        elif any(ch.isspace() for ch in value):
            raise ValueError("金鑰中不能有空白")
    elif kind == "text":
        value = _text(spec, raw, 500)
    elif kind == "url":
        value = _text(spec, raw, 2000).rstrip("/")
        parsed = urlsplit(value)
        if not (spec.optional and value == "") and (parsed.scheme not in ("http", "https") or not parsed.hostname):
            raise ValueError("請填 http:// 或 https:// 開頭的完整網址")
    elif kind == "choice":
        value = raw if isinstance(raw, str) else ""
        if value not in {choice for choice, _ in spec.choices}:
            raise ValueError("不是可用的選項")
    elif kind == "bool":
        if isinstance(raw, bool):
            value = raw
        elif isinstance(raw, str) and raw.lower() in ("true", "false"):
            value = raw.lower() == "true"
        else:
            raise ValueError("必須是開或關")
    elif kind in ("int", "float"):
        if isinstance(raw, bool):
            raise ValueError("必須是數字")
        try:
            value = int(raw) if kind == "int" else float(raw)
        except (TypeError, ValueError):
            raise ValueError("必須是數字") from None
        if kind == "int" and isinstance(raw, float) and raw != int(raw):
            raise ValueError("必須是整數")
        if spec.minimum is not None and value < spec.minimum:
            raise ValueError(f"不能小於 {spec.minimum:g}")
        if spec.maximum is not None and value > spec.maximum:
            raise ValueError(f"不能大於 {spec.maximum:g}")
    elif kind == "ids":
        parts = raw if isinstance(raw, list) else str(raw or "").split(",")
        ids: List[str] = []
        for part in parts:
            token = str(part).strip()
            if not token:
                continue
            if spec.numeric_ids and not re.fullmatch(r"-?\d{1,20}", token):
                raise ValueError(f"「{token[:20]}」不是數字 ID")
            if not spec.numeric_ids and not re.fullmatch(r"[A-Za-z0-9_\-]{1,100}", token):
                raise ValueError(f"「{token[:20]}」不是有效的 ID")
            if token not in ids:
                ids.append(token)
        value = ",".join(ids)
    else:  # pragma: no cover - SPECS is static
        raise ValueError("未知的設定類型")
    if spec.check:
        problem = spec.check(value)
        if problem:
            raise ValueError(problem)
    return value


def _serialize(spec: Spec, value: Any) -> str:
    if spec.kind == "bool":
        return "true" if value else "false"
    return str(value)


def _deserialize(spec: Spec, stored: str) -> Any:
    if spec.kind == "bool":
        return stored == "true"
    if spec.kind == "int":
        return int(stored)
    if spec.kind == "float":
        return float(stored)
    return stored


# ── Storage ─────────────────────────────────────────────────────

def _read_rows(conn) -> Dict[str, Tuple[str, bool]]:
    try:
        rows = conn.execute("SELECT key, value, is_secret FROM app_settings").fetchall()
    except sqlite3.Error:  # a database from before the table existed
        return {}
    return {row["key"]: (row["value"], bool(row["is_secret"])) for row in rows}


def _stored_values() -> Tuple[Dict[str, Any], Set[str], Optional[str]]:
    """App-saved values by key (decrypted), keys that cannot be decrypted, saved fingerprint."""
    with closing(get_db_connection()) as conn:
        rows = _read_rows(conn)
    values: Dict[str, Any] = {}
    broken: Set[str] = set()
    for key, (stored, is_secret) in rows.items():
        spec = SPEC_BY_KEY.get(key)
        if spec is None:
            continue
        try:
            plain = secret_box.decrypt(stored) if is_secret else stored
            values[key] = _deserialize(spec, plain)
        except (secret_box.SecretUnavailable, ValueError):
            broken.add(key)
    fingerprint = rows.get(META_FINGERPRINT, (None, False))[0]
    return values, broken, fingerprint


def baseline_value(spec: Spec) -> Any:
    """What .env (or the built-in default) says, regardless of the app's value."""
    with _lock:
        if spec.field in _baseline:
            return _baseline[spec.field]
    return getattr(settings, spec.field)


def default_value(spec: Spec) -> Any:
    return Settings.model_fields[spec.field].default


def _env_provides(spec: Spec) -> bool:
    value = baseline_value(spec)
    return value not in ("", None) and value != default_value(spec)


# ── Applying to the running process ─────────────────────────────

def _run_sync_hooks(keys: Iterable[str]) -> None:
    hooks = {SPEC_BY_KEY[key].hook for key in keys if key in SPEC_BY_KEY}
    if "llm" in hooks:
        from app.providers import reset_providers
        reset_providers()
    if "limiter" in hooks:
        from app.providers.rate_limiter import limiter
        limiter.reconfigure(settings.LLM_MIN_REQUEST_INTERVAL, settings.LLM_MAX_CONCURRENCY)


def apply_overrides() -> List[str]:
    """Make the running settings match the database; returns the keys whose value changed."""
    values, broken, _ = _stored_values()
    if broken & GENERATED_KEYS or not GENERATED_KEYS <= set(values):
        # Half a key pair is worse than none: a public key without its private
        # key would make browsers subscribe to something the server cannot sign for.
        values = {key: value for key, value in values.items() if key not in GENERATED_KEYS}
    changed: List[str] = []
    with _lock:
        _undecryptable.clear()
        _undecryptable.update(broken)
        for spec in SPECS:
            current = getattr(settings, spec.field)
            if spec.key in values:
                _baseline.setdefault(spec.field, current)
                target = values[spec.key]
            elif spec.field in _baseline:
                target = _baseline.pop(spec.field)
            else:
                continue
            if current != target:
                setattr(settings, spec.field, target)
                changed.append(spec.key)
    if broken:
        logger.warning("Saved settings cannot be decrypted with the current master key: %s",
                       ", ".join(sorted(broken)))
    _run_sync_hooks(changed)
    return changed


def restore_baseline() -> None:
    """Put every overridden setting back to its .env/default value (used between tests)."""
    with _lock:
        restored = [spec.key for spec in SPECS if spec.field in _baseline]
        for field, value in _baseline.items():
            setattr(settings, field, value)
        _baseline.clear()
        _undecryptable.clear()
    _run_sync_hooks(restored)


def save(values: Optional[Dict[str, Any]] = None, reset: Iterable[str] = (), action: str = "set",
         system: bool = False, *, cloud_consent: bool = False) -> List[str]:
    """Validate, store and apply. `reset` drops the app's value so .env/default applies again.

    `system` lets OmniKeep itself write the generated settings (the push key pair),
    which the settings page can never set or reset.
    """
    values = dict(values or {})
    reset = list(dict.fromkeys(reset))
    errors: Dict[str, str] = {}
    typed: Dict[str, Any] = {}
    for key, raw in values.items():
        spec = SPEC_BY_KEY.get(key)
        if spec is None:
            errors[key] = "這個設定不能在 App 內修改"
            continue
        if spec.generated and not system:
            errors[key] = "這個設定由 OmniKeep 自動產生，不能手動修改"
            continue
        try:
            typed[key] = normalize(spec, raw)
        except ValueError as exc:
            errors[key] = str(exc)
    for key in reset:
        if key not in SPEC_BY_KEY:
            errors[key] = "這個設定不能在 App 內修改"
        elif SPEC_BY_KEY[key].generated and not system:
            errors[key] = "這個設定由 OmniKeep 自動產生，不能手動修改"
        elif key in typed:
            errors[key] = "不能同時修改又改回 .env"
    if "OPENAI_BASE_URL" in typed or "OPENAI_BASE_URL" in reset:
        url_spec = SPEC_BY_KEY["OPENAI_BASE_URL"]
        new_url = str(typed.get("OPENAI_BASE_URL", baseline_value(url_spec))).rstrip("/")
        key_decided = "OPENAI_API_KEY" in typed  # a new key, or explicitly none
        if new_url != settings.OPENAI_BASE_URL.rstrip("/") and settings.OPENAI_API_KEY and not key_decided:
            # The saved key must not silently travel to a host it was never issued for.
            errors["OPENAI_API_KEY"] = "更換 API 位址時，請一併重新輸入 API 金鑰"
    from app import outbound
    destinations = {}
    for name, field in outbound.LEGACY.items():
        new_credential = name == "llm" and typed.get("OPENAI_API_KEY") and not settings.OPENAI_API_KEY
        if field in typed or field in reset or new_credential:
            old = getattr(settings, field)
            url = typed.get(field, baseline_value(SPEC_BY_KEY[field]) if field in reset else old)
            if url:
                try:
                    outbound.confirm(url, cloud_consent or system, None if new_credential else old)
                    destinations[name] = url
                except ValueError as exc:
                    errors[field] = str(exc)
    if typed.get("GEMINI_API_KEYS"):
        if not settings.gemini_keys and not (cloud_consent or system):
            errors["GEMINI_API_KEYS"] = outbound.CONSENT
        destinations["gemini"] = outbound.GEMINI
    if errors:
        raise SettingsError(errors)

    now = _now()
    with _lock, closing(get_db_connection()) as conn, conn:
        for name, url in destinations.items():
            outbound.pin(conn, name, url)
        for key, value in typed.items():
            spec = SPEC_BY_KEY[key]
            stored = _serialize(spec, value)
            if spec.secret:
                stored = secret_box.encrypt(stored)
            conn.execute(
                "INSERT INTO app_settings (key, value, is_secret, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, is_secret = excluded.is_secret, "
                "updated_at = excluded.updated_at",
                (key, stored, int(spec.secret), now),
            )
            event = "clear" if spec.secret and value == "" else action
            conn.execute("INSERT INTO app_settings_audit (key, action, created_at) VALUES (?, ?, ?)",
                         (key, event, now))
        for key in reset:
            conn.execute("DELETE FROM app_settings WHERE key = ?", (key,))
            conn.execute("INSERT INTO app_settings_audit (key, action, created_at) VALUES (?, 'reset', ?)",
                         (key, now))
        if any(SPEC_BY_KEY[key].secret for key in typed):
            conn.execute(
                "INSERT INTO app_settings (key, value, is_secret, updated_at) VALUES (?, ?, 0, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (META_FINGERPRINT, secret_box.fingerprint(create=True), now),
            )
    if typed or reset:
        logger.info("Settings changed in the app (%s): %s", action, ", ".join([*typed, *reset]))
    changed = apply_overrides()
    touched = set(typed) | set(reset)
    from app import ai_status
    if any(SPEC_BY_KEY[k].hook == "llm" for k in touched):
        ai_status.forget("llm", "embeddings", "gemini")
    from app import ai_connections
    if touched & ai_connections.LEGACY_KEYS:
        # Older clients still save the flat AI settings; carry them into the migrated connections.
        ai_connections.sync_from_settings(touched)
    return sorted(set(changed) | touched)


def _importable(saved: Iterable[str]) -> List[str]:
    saved = set(saved)
    keys = [spec.key for spec in SPECS if spec.key not in saved and _env_provides(spec)]
    if not GENERATED_KEYS <= set(keys):
        # The push key pair moves only as a pair, and only while the app holds none.
        keys = [key for key in keys if key not in GENERATED_KEYS]
    return keys


def import_env() -> List[str]:
    """Copy every value .env currently provides into the app, so .env can be emptied."""
    with closing(get_db_connection()) as conn:
        saved = set(_read_rows(conn))
    values = {key: baseline_value(SPEC_BY_KEY[key]) for key in _importable(saved)}
    if values:
        save(values, action="import", system=True)
    return sorted(values)


# ── Description for the settings page ──────────────────────────

def _hint(spec: Spec, value: str) -> str:
    parts = [p for p in value.split(",") if p] if spec.multi else ([value] if value else [])
    tails = ["…" + p[-4:] for p in parts if len(p) >= 12]
    if spec.multi and parts:
        return f"{len(parts)} 把" + (f"（{'、'.join(tails)}）" if tails else "")
    return tails[0] if tails else ""


def describe() -> Dict[str, Any]:
    values, broken, saved_fingerprint = _stored_values()
    groups = []
    for group_id, group_label in GROUPS:
        fields = []
        for spec in (s for s in SPECS if s.group == group_id and not s.generated):
            source = "app" if spec.key in values else ("env" if _env_provides(spec) else "default")
            field: Dict[str, Any] = {
                "key": spec.key, "label": spec.label, "kind": spec.kind, "help": spec.help,
                "source": source, "env_available": _env_provides(spec),
            }
            if spec.choices:
                field["choices"] = [{"value": v, "label": label} for v, label in spec.choices]
            if spec.minimum is not None:
                field["min"] = spec.minimum
            if spec.maximum is not None:
                field["max"] = spec.maximum
            effective = getattr(settings, spec.field)
            if spec.secret:
                field["configured"] = bool(effective)
                field["hint"] = _hint(spec, effective or "")
                field["undecryptable"] = spec.key in broken
            else:
                field["value"] = [p for p in effective.split(",") if p] if spec.kind == "ids" else effective
                if field["env_available"]:
                    base = baseline_value(spec)
                    field["env_value"] = [p for p in base.split(",") if p] if spec.kind == "ids" else base
            fields.append(field)
        groups.append({"id": group_id, "label": group_label, "fields": fields})

    from app import vapid
    from app.security import configured_key
    current_fingerprint = secret_box.fingerprint(create=False)
    key_path = secret_box.key_file_path()
    return {
        "groups": groups,
        "secret_key": {
            "source": secret_box.key_source(),
            "path": str(key_path) if secret_box.key_source() == "file" else None,
            "exists": current_fingerprint is not None,
            "changed": bool(saved_fingerprint and current_fingerprint and saved_fingerprint != current_fingerprint),
            "undecryptable": sorted(broken),
        },
        "env_importable": _importable(set(values) | broken),
        "push": vapid.status(),
        "bootstrap": [
            {"key": "HOST", "value": settings.HOST},
            {"key": "PORT", "value": settings.PORT},
            {"key": "DATABASE_PATH", "value": settings.DATABASE_PATH},
            {"key": "API_KEY", "value": "已設定" if configured_key() else "未設定"},
        ],
    }


# ── Audit log ───────────────────────────────────────────────────

def label_for(key: str) -> str:
    if key == MASTER_KEY_AUDIT:
        return "主金鑰"
    if key.startswith("ai_connection:"):
        return f"AI 連線 #{key.split(':', 1)[1]}"
    if key.startswith("ai_slot:"):
        from app.ai_connections import SLOT_LABELS
        return f"AI 用途：{SLOT_LABELS.get(key.split(':', 1)[1], key)}"
    spec = SPEC_BY_KEY.get(key)
    return spec.label if spec else key


def audit_log(limit: int = 50, before_id: Optional[int] = None) -> Dict[str, Any]:
    """Newest first: which setting, what happened, when. The table never holds values."""
    limit = max(1, min(int(limit), 200))
    query = "SELECT id, key, action, created_at FROM app_settings_audit"
    params: List[Any] = []
    if before_id is not None:
        query += " WHERE id < ?"
        params.append(int(before_id))
    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit + 1)
    with closing(get_db_connection()) as conn:
        rows = conn.execute(query, params).fetchall()
    group_labels = dict(GROUPS)
    entries = []
    for row in rows[:limit]:
        spec = SPEC_BY_KEY.get(row["key"])
        if spec:
            group = group_labels.get(spec.group, "")
        elif row["key"].startswith(("ai_connection:", "ai_slot:")):
            group = group_labels["ai"]
        else:
            group = "系統" if row["key"] == MASTER_KEY_AUDIT else ""
        entries.append({
            "id": row["id"], "key": row["key"], "label": label_for(row["key"]), "group": group,
            "action": row["action"], "created_at": row["created_at"],
        })
    return {"entries": entries, "has_more": len(rows) > limit}


# ── Master key rotation ─────────────────────────────────────────

class RotationError(RuntimeError):
    pass


def rotate_master_key() -> Dict[str, Any]:
    """Re-encrypt every stored credential under a fresh master key.

    1. The key file is copied to <key file>.<UTC time>.bak.
    2. The key file becomes [new key, old keys...]: everything stays readable,
       and a running server (it reloads the file when the file changes) already
       encrypts new values with the new key.
    3. Every encrypted row is re-encrypted in one transaction.
    4. The key file is cut down to the new key; the old ones live on only in the backup.
    A crash between steps leaves a keyring that still reads every value; run it again.
    """
    if secret_box.key_source() == "env":
        raise RotationError("The master key comes from OMNIKEEP_SECRET_KEY; only a key file can be rotated")
    path = secret_box.key_file_path()
    if not path.is_file():
        raise RotationError("There is no master key file yet; it is created when a credential is first saved")
    old_keys = secret_box.read_keyring(path)
    if not old_keys:
        raise RotationError("The master key file is empty")
    backup = secret_box.backup_keyring(path)
    fresh = secret_box.new_key()
    secret_box.write_keyring(path, [fresh, *old_keys])
    secret_box.clear_cache()
    keyring = secret_box.keyring_of([fresh, *old_keys])

    rotated: List[str] = []
    failed: List[str] = []
    now = _now()
    with _lock, closing(get_db_connection()) as conn:
        conn.execute("BEGIN IMMEDIATE")  # no other writer between reading and rewriting
        try:
            rows = conn.execute("SELECT key, value FROM app_settings WHERE is_secret = 1").fetchall()
            for row in rows:
                try:
                    token = secret_box.reencrypt(row["value"], keyring)
                except secret_box.SecretUnavailable:
                    failed.append(row["key"])  # already unreadable before the rotation
                    continue
                conn.execute("UPDATE app_settings SET value = ? WHERE key = ?", (token, row["key"]))
                rotated.append(row["key"])
            from app.ai_connections import rotate_keys
            more_rotated, more_failed = rotate_keys(conn, keyring)
            rotated += more_rotated
            failed += more_failed
            conn.execute(
                "INSERT INTO app_settings (key, value, is_secret, updated_at) VALUES (?, ?, 0, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (META_FINGERPRINT, secret_box.key_fingerprint(fresh), now),
            )
            conn.execute("INSERT INTO app_settings_audit (key, action, created_at) VALUES (?, 'rotate', ?)",
                         (MASTER_KEY_AUDIT, now))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    secret_box.write_keyring(path, [fresh])
    secret_box.clear_cache()
    logger.info("Master key rotated: %d values re-encrypted, %d could not be read", len(rotated), len(failed))
    return {"rotated": sorted(rotated), "failed": sorted(failed), "backup": str(backup), "key_file": str(path)}
