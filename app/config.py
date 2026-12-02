import os
import sys
from pathlib import Path
from typing import List
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, field_validator

BASE_DIR = Path(__file__).resolve().parent.parent

class Settings(BaseSettings):
    HOST: str = "127.0.0.1"
    PORT: int = 5000
    API_KEY: str = ""
    # A browser on this same machine signs in without typing the key; every other device
    # still needs it (app/routers/session.py). Switched off in the app's settings, or here.
    LOCAL_AUTO_LOGIN: bool = True
    # Experimental features (設定 › 實驗功能): whether each one is shown in the app. They hide
    # the feature only; the radar's background scans have their own switch (radar_settings).
    EXPERIMENT_RADAR: bool = False
    EXPERIMENT_WATCH: bool = False
    EXPERIMENT_DAILY_REVIEW: bool = False
    # 待決 (agent evaluations): 2 evaluations in the owner's own database by 2026-11-26, and a new
    # install has no use for a tab in the phone's five-slot bar (2026-11-26 review, KEEP-B-07).
    EXPERIMENT_EVAL: bool = False
    # Extra host names MCP over HTTP accepts besides loopback and the Tailscale names found at
    # startup, comma-separated (app/mcp_http.py).
    MCP_ALLOWED_HOSTS: str = ""
    # Tool profile registered on the MCP server: core (7 lean tools, default), review, setup,
    # labs, legacy, full, all, or a comma-separated combination such as "core,review".
    MCP_PROFILE: str = "core"
    CORS_ORIGINS: List[str] = []
    BACKGROUND_SERVICES_ENABLED: bool = True
    RELEVANCE_CONCURRENCY: int = 2
    RELEVANCE_QUEUE_SIZE: int = 100
    ENABLE_BROWSER_FALLBACK: bool = False
    
    # Primary LLM Configuration (OpenAI-Compatible Endpoint: OpenAI, DeepSeek, Ollama, Groq, etc.)
    PRIMARY_LLM_PROVIDER: str = "openai_compatible"
    OPENAI_BASE_URL: str = "https://api.openai.com/v1"
    OPENAI_API_KEY: str = ""
    PRIMARY_MODEL: str = "gpt-4o-mini"
    OPENAI_MODEL_RAW: str = Field(default="", validation_alias="OPENAI_MODEL")
    
    # Gemini Configuration
    GEMINI_API_KEYS_RAW: str = Field(default="", validation_alias="GEMINI_API_KEYS")
    GEMINI_MODEL: str = "gemini-2.5-flash"

    # Ask Brain (Second Brain Q&A with Grounded Citations)
    # Local Strata / Qwen3.8-Flash-Next 125B MoE or Qwen3 via Ollama with cloud failover
    BRAIN_PROVIDER: str = "ollama"
    BRAIN_BASE_URL: str = "http://127.0.0.1:11434"
    BRAIN_MODEL: str = "qwen3:8b"
    BRAIN_API_KEY: str = ""
    BRAIN_MAX_CITATIONS: int = 5
    # Ollama defaults to a 2048/4096-token window, which truncates the cited context.
    BRAIN_NUM_CTX: int = 16384
    
    # Personalisation for analysis prompts (entered in the app; empty keeps prompts neutral)
    USER_BACKGROUND: str = ""
    LOCAL_HARDWARE: str = ""
    ANALYSIS_DEPTH: str = "standard"  # standard | concise | technical | actionable (app/pipeline.py)

    # Storage (Always absolute path anchored to Hub root)
    DATABASE_PATH: str = str(BASE_DIR / "omnikeep.db")
    # Append-only receipt ledger for digested/dismissed items; empty defaults to <DATABASE_PATH parent>/internalized_ledger.jsonl.
    INTERNALIZED_LEDGER_PATH: str = ""

    # Free-service cards fetched from the repo twice a day (app/catalog_remote.py); only data fields,
    # never where a key is sent. False keeps the cards shipped with this version.
    CATALOG_AUTO_UPDATE: bool = True
    CATALOG_UPDATE_URL: str = "https://raw.githubusercontent.com/b40609/OmniKeep/main/catalog/omnikeep-catalog.json"

    # Browser Session & Cookie Bridge Configuration
    BROWSER_COOKIE_SOURCE: str = "chrome"
    BROWSER_COOKIE_FILE: str = "cookies.txt"
    # CDP bridge: Chrome 127+ App-Bound Encryption + DB file lock make yt-dlp
    # live extraction impossible, so we fetch decrypted cookies over the
    # DevTools protocol from a dedicated automation profile instead.
    BROWSER_CDP_PORT: int = 9222
    BROWSER_CDP_PROFILE_DIR: str = str(Path.home() / "AppData" / "Local" / "OmniKeep" / "chrome-cdp" if sys.platform == "win32" else Path.home() / ".omnikeep" / "chrome-cdp")
    BROWSER_CDP_AUTOLAUNCH: bool = True
    BROWSER_CDP_HEADLESS: bool = True

    # Telegram Bot Configuration
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_ALLOWED_USER_IDS_RAW: str = Field(default="", validation_alias="TELEGRAM_ALLOWED_USER_IDS")

    # PWA Web Push (VAPID, RFC 8292). Generated on first start and stored in the app's
    # settings (app/vapid.py); a pair set in .env is used instead. Replacing the pair
    # invalidates every existing browser subscription.
    VAPID_PUBLIC_KEY: str = ""
    VAPID_PRIVATE_KEY: str = ""
    # Contact for push services: mailto: address or https URL (Apple rejects anything else).
    VAPID_SUBJECT: str = ""

    # Radar Engine Configuration. Whether and how often it scans is set in the radar
    # settings UI. RADAR_ENABLED is only read once, to carry an older database's state
    # into that toggle (app/database.py init_db).
    RADAR_ENABLED: bool = False
    GITHUB_TOKEN: str = ""

    # Radar cost gate (A-minimal): analyze only the best candidates per cycle;
    # the rest are stored as pending stubs and backfilled in later cycles.
    RADAR_MAX_ANALYZE_PER_CYCLE: int = 3
    # Analyzed radar items scoring at/above the threshold are flagged as high scorers for the legacy
    # auto_star_push. They are no longer starred (2026-11-29): only the owner's star or 想看 in the
    # deck brings a radar card into the main inbox. RADAR_AUTOSTAR_ENABLED is read by nothing now and
    # stays only so an older .env that sets it still loads.
    RADAR_AUTOSTAR_ENABLED: bool = True
    RADAR_AUTOSTAR_THRESHOLD: float = 2.5

    # B-full: sqlite-vec, monolith snapshot & vector deduplication
    SNAPSHOT_DIR: str = str(BASE_DIR / "snapshots")
    # Item covers fetched by the server (app/cover_proxy.py); safe to delete, refilled on demand.
    COVER_CACHE_DIR: str = str(BASE_DIR / "cover_cache")
    # One JSON line per analysis: which model answered, fallbacks, tokens (app/analysis_trace.py).
    TRACE_DIR: str = str(BASE_DIR / "traces")
    TRACE_KEEP_DAYS: int = 90
    # 0 = each model's full width (app.embedding_profiles); a number fixes it for every model.
    EMBEDDING_DIM: int = 0
    EMBEDDING_MODEL: str = "embeddinggemma-2"
    OLLAMA_BASE_URL: str = "http://127.0.0.1:11434"

    # Multi-sink backup (self-hosters pick their own: local folder / rclone cloud / git repo)
    BACKUP_SINK: str = "local"          # local | rclone | git | off
    BACKUP_DIR: str = str(BASE_DIR / "backups")
    BACKUP_KEEP: int = 14               # rotating local snapshots to keep
    BACKUP_RCLONE_REMOTE: str = ""      # e.g. "gdrive:OmniKeep"
    BACKUP_GIT_REPO_DIR: str = ""       # local clone of a private repo to auto-commit into
    BACKUP_HOUR: int = 4                # daily backup window (local time)

    # LLM rate-limit protection (client-side pacing shared by all callers).
    # Cloud LLMs may enforce rate limits (RPM);
    # carry a low requests-per-minute ceiling — pace conservatively by default
    # and let the adaptive limiter ease off when the account allows more.
    LLM_MIN_REQUEST_INTERVAL: float = 2.5   # seconds between request starts (≈24 RPM); adapts up on 429
    LLM_MAX_CONCURRENCY: int = 2            # parallel in-flight LLM calls

    # Longest one queued link may take (fetch, transcription, analysis) before the queue worker
    # gives up on that attempt and retries it. Speech to text of a long video and a video model
    # can each take over ten minutes, so keep it generous; 0 or less turns the limit off.
    INGEST_TASK_TIMEOUT_SECONDS: int = 1800

    # LINE Messaging API Configuration
    LINE_CHANNEL_SECRET: str = ""
    LINE_CHANNEL_ACCESS_TOKEN: str = ""
    LINE_ALLOWED_USER_IDS_RAW: str = Field(default="", validation_alias="LINE_ALLOWED_USER_IDS")

    # Optional local OmniKit repository path for background L0/L1 tool evaluation
    OMNIKIT_REPO_PATH: str = ""

    @field_validator("DATABASE_PATH", "INTERNALIZED_LEDGER_PATH")
    @classmethod
    def resolve_db_path(cls, v: str) -> str:
        if not v:
            return ""
        p = Path(v)
        if not p.is_absolute():
            return str((BASE_DIR / p).resolve())
        return str(p.resolve())

    @field_validator("BROWSER_COOKIE_FILE")
    @classmethod
    def resolve_cookie_file(cls, v: str) -> str:
        if not v:
            return ""
        p = Path(v)
        if not p.is_absolute():
            return str((BASE_DIR / p).resolve())
        return str(p.resolve())

    model_config = SettingsConfigDict(
        env_file=None if os.environ.get("OMNIKEEP_TESTING") == "1" else str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore"
    )

    @property
    def OPENAI_MODEL(self) -> str:
        return self.OPENAI_MODEL_RAW or self.PRIMARY_MODEL

    @property
    def gemini_keys(self) -> List[str]:
        if not self.GEMINI_API_KEYS_RAW:
            return []
        return [k.strip() for k in self.GEMINI_API_KEYS_RAW.split(",") if k.strip()]

    @property
    def telegram_allowed_ids(self) -> List[int]:
        if not self.TELEGRAM_ALLOWED_USER_IDS_RAW:
            return []
        res = []
        for x in self.TELEGRAM_ALLOWED_USER_IDS_RAW.split(","):
            s = x.strip()
            if s.lstrip("-").isdigit():
                res.append(int(s))
        return res

    @property
    def line_allowed_ids(self) -> List[str]:
        if not self.LINE_ALLOWED_USER_IDS_RAW:
            return []
        return [x.strip() for x in self.LINE_ALLOWED_USER_IDS_RAW.split(",") if x.strip()]

    @property
    def has_cookie_file(self) -> bool:
        return bool(self.BROWSER_COOKIE_FILE and Path(self.BROWSER_COOKIE_FILE).is_file())

settings = Settings()
