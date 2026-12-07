"""Zero-side-effect loopback engine discovery, fingerprinting, managed-runner exclusion (B3),
and model-level locality classification (B2).

Verified H1 invariant (2026-12-07 on llama.cpp b13007):
- GET /health, /props, /v1/models DO NOT reset --sleep-idle-seconds and DO NOT wake sleeping models.
- GET /slots DOES reset --sleep-idle-seconds -> NEVER called by discovery or routine liveness checks.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import secrets
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple
from urllib.parse import urlsplit

import httpx

from app.local_ai.config import INSTANCE_HEADER, INSTANCE_NONCE, ProbeDisabledInTests, is_testing

logger = logging.getLogger("omnikeep.local_ai.discovery")

COMMON_LOCAL_PORTS: Tuple[int, ...] = (
    8090, 11434, 8080, 1234, 8000, 8081, 5001, 5000, 1337, 30000, 4000,
)

MAX_PROBE_BYTES = 256 * 1024
PROBE_CONNECT_TIMEOUT = 0.3
PROBE_READ_TIMEOUT = 1.5

# Known managed runner directory markers & parent process names (B3).
_MANAGED_RUNNER_PATH_FRAGMENTS = (
    "/ollama/lib/ollama/",
    "/ollama/runners/",
    "/.lmstudio/",
    "/lm-studio/",
    "/llama-swap/",
)
_MANAGED_PARENT_NAMES = frozenset({
    "ollama", "ollama.exe", "ollama_app", "ollama app.exe",
    "llama-swap", "llama-swap.exe",
    "lm studio", "lm studio.exe", "lms", "lms.exe",
})

# Safe allowlisted CLI flags only (never record --api-key or full command line).
_SAFE_CLI_VALUE_FLAGS = frozenset({
    "--ctx-size", "-c", "--parallel", "-np", "--sleep-idle-seconds",
    "-ngl", "--n-gpu-layers", "--gpu-layers", "-t", "--threads",
})
_SAFE_CLI_BOOL_FLAGS = frozenset({"--mmproj", "--embedding", "--embeddings", "--reranking"})


@dataclass(frozen=True)
class ProbeResponse:
    status_code: int
    headers: Dict[str, str]
    body: bytes

    def header(self, name: str) -> str:
        low = name.lower()
        for k, v in self.headers.items():
            if k.lower() == low:
                return v
        return ""

    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json_obj(self) -> Any:
        raw = self.text().lstrip("\ufeff \t\r\n")
        if not raw or raw.startswith("<"):
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return None


class ProbeTransport(Protocol):
    async def get(self, host: str, port: int, path: str) -> Optional[ProbeResponse]:
        ...


def is_loopback_literal(host: str) -> bool:
    """Strict loopback IP literal check (rejects 'localhost' DNS names & non-loopback IPs)."""
    clean = (host or "").strip().strip("[]")
    if not clean:
        return False
    try:
        return ipaddress.ip_address(clean).is_loopback
    except ValueError:
        return False


def normalize_loopback_host(host: str) -> Optional[str]:
    clean = (host or "").strip().strip("[]").lower()
    if clean == "localhost":
        return "127.0.0.1"
    if is_loopback_literal(clean):
        return clean
    return None


def parse_loopback_base_url(base_url: str) -> Optional[Tuple[str, int]]:
    try:
        parsed = urlsplit((base_url or "").strip())
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    host = normalize_loopback_host(parsed.hostname)
    if not host:
        return None
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return host, int(port)


class SafeProbeTransport:
    """GET-only, loopback-IP-literal-only, no-redirect, no-auth, size-capped probe transport."""

    def __init__(self, *, allow_in_tests: bool = False):
        self._allow_in_tests = allow_in_tests

    async def get(self, host: str, port: int, path: str) -> Optional[ProbeResponse]:
        if is_testing() and not self._allow_in_tests:
            raise ProbeDisabledInTests(f"Refused real loopback probe to {host}:{port}{path} under OMNIKEEP_TESTING=1")
        if not is_loopback_literal(host):
            raise ValueError(f"SafeProbeTransport only allows loopback IP literals, got {host!r}")
        if not path.startswith("/"):
            path = "/" + path
        url_host = f"[{host}]" if ":" in host else host
        url = f"http://{url_host}:{int(port)}{path}"
        timeout = httpx.Timeout(connect=PROBE_CONNECT_TIMEOUT, read=PROBE_READ_TIMEOUT, write=0.5, pool=0.5)
        try:
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                async with client.stream("GET", url, headers={"Accept": "application/json, text/plain"}) as resp:
                    chunks: List[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        if total + len(chunk) > MAX_PROBE_BYTES:
                            chunks.append(chunk[: MAX_PROBE_BYTES - total])
                            break
                        chunks.append(chunk)
                        total += len(chunk)
                    return ProbeResponse(
                        status_code=resp.status_code,
                        headers={k.lower(): v for k, v in resp.headers.items()},
                        body=b"".join(chunks),
                    )
        except (httpx.HTTPError, OSError):
            return None


# ── B3: Managed runner filtering & safe process inspection ──────────────────────


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    name: str
    exe_path: str
    parent_names: Tuple[str, ...] = ()
    listen_ports: Tuple[int, ...] = ()
    safe_flags: Dict[str, Any] = field(default_factory=dict)


def is_managed_runner(exe_path: str, parent_names: Sequence[str] = ()) -> bool:
    """True when a process is an internal runner owned by Ollama / LM Studio / llama-swap (B3)."""
    norm_path = (exe_path or "").replace("\\", "/").lower()
    if any(frag in norm_path for frag in _MANAGED_RUNNER_PATH_FRAGMENTS):
        return True
    for pname in parent_names:
        if (pname or "").strip().lower() in _MANAGED_PARENT_NAMES:
            return True
    return False


def extract_safe_cli_flags(cmdline: Sequence[str]) -> Dict[str, Any]:
    """Extract only safe allowlisted capability flags from a process command line (never secrets)."""
    out: Dict[str, Any] = {}
    i = 0
    args = list(cmdline or ())
    while i < len(args):
        tok = str(args[i])
        if tok in _SAFE_CLI_BOOL_FLAGS:
            key = tok.lstrip("-")
            if tok == "--mmproj":
                out["mmproj"] = True
                i += 2  # skip path value without recording it
                continue
            out[key] = True
        elif tok in _SAFE_CLI_VALUE_FLAGS and i + 1 < len(args):
            val = str(args[i + 1])
            if re.fullmatch(r"-?\d+", val):
                out[tok.lstrip("-")] = int(val)
            i += 2
            continue
        i += 1
    return out


def inspect_local_processes() -> List[ProcessInfo]:
    """Inspect local listening processes for PID-to-Port mapping & managed_runner exclusion ONLY.

    Never used as a candidate port discovery source (B3); hard-disabled under OMNIKEEP_TESTING=1.
    """
    if is_testing():
        return []
    try:
        import psutil
    except ImportError:
        return []
    out: List[ProcessInfo] = []
    for proc in psutil.process_iter(["pid", "name", "exe", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if not any(k in name for k in ("llama", "ollama", "vllm", "lmstudio", "lms", "kobold", "sglang")):
                continue
            exe = proc.info.get("exe") or ""
            parents: List[str] = []
            cur = proc
            for _ in range(4):
                parent = cur.parent()
                if parent is None:
                    break
                parents.append(parent.name())
                cur = parent
            ports: List[int] = []
            try:
                for conn in proc.net_connections(kind="inet"):
                    if conn.status == psutil.CONN_LISTEN and conn.laddr:
                        ports.append(int(conn.laddr.port))
            except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
                pass
            flags = extract_safe_cli_flags(proc.info.get("cmdline") or ())
            out.append(ProcessInfo(
                pid=int(proc.info["pid"]),
                name=name,
                exe_path=exe,
                parent_names=tuple(parents),
                listen_ports=tuple(sorted(set(ports))),
                safe_flags=flags,
            ))
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
    return out


# ── B2 + K1: Model-level locality classification (inference execution locality, not just endpoint URL) ──


_CLOUD_MODEL_TOKEN = re.compile(r"(^|[:/\-_.\s])cloud($|[:/\-_.\s])", re.IGNORECASE)
_REMOTE_META_KEYS = ("remote_host", "remote_model", "remote_url", "cloud_host", "cloud_provider")


def _is_loopback_or_private_url(raw_url: str) -> bool:
    """True when URL points strictly to loopback or RFC1918 private network (K1 llama-swap upstream check)."""
    try:
        parsed = urlsplit((raw_url or "").strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").strip().strip("[]").lower()
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(host)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return bool(addr.is_loopback or addr.is_private)
    except ValueError:
        return False


def classify_model_locality(
    base_url: str,
    engine_kind: str,
    model_id: str,
    *,
    model_meta: Optional[Dict[str, Any]] = None,
    topology: str = "single",
) -> Tuple[str, str]:
    """Classify locality at `(endpoint, model)` granularity -> `(locality, reason)` (B2 + K1).

    `locality` is one of `"local"`, `"remote"`, `"unknown"`.
    Both `"remote"` and `"unknown"` are treated as cloud; private lane accepts ONLY `locality == "local"`.
    """
    if parse_loopback_base_url(base_url) is None:
        return "remote", "端點位址非 loopback"
    if topology == "remote_proxy" or engine_kind in ("remote_proxy", "proxy"):
        return "unknown", "端點為代理伺服器，無法確認未轉送雲端（視同 cloud）"

    mid = (model_id or "").strip()
    meta = model_meta or {}
    eng = (engine_kind or "").strip().lower()

    # K1: Ollama local API can run Ollama Cloud models (docs.ollama.com/cloud) -> always cloud
    if _CLOUD_MODEL_TOKEN.search(mid) or (eng == "ollama" and "cloud" in mid.lower()):
        return "remote", f"模型名稱 {mid} 帶有雲端標記（實際推論在雲端）"
    for rkey in _REMOTE_META_KEYS:
        if meta.get(rkey):
            return "remote", f"引擎中繼資料帶遠端欄位 {rkey}，判定為雲端推論"

    # K1: llama-swap must be judged per-model; non-loopback/non-private or unknown upstream -> cloud
    if eng in ("llama-swap", "swap_proxy") or topology == "swap_proxy":
        if meta.get("upstream_remote"):
            return "remote", "llama-swap 上游指向遠端端點"
        upstream_url = str(meta.get("upstream_url") or meta.get("proxy") or "").strip()
        if not upstream_url:
            return "unknown", "llama-swap 缺少該模型上游位址中繼資料，保守視同 cloud"
        if not _is_loopback_or_private_url(upstream_url):
            return "remote", f"llama-swap 上游 {upstream_url} 非 loopback/私網，判定為 cloud"
        return "local", "llama-swap 該模型上游經確認為本機或私網"

    if eng in ("llamacpp", "ollama", "lmstudio", "vllm", "sglang", "koboldcpp"):
        if not mid:
            return "unknown", "模型名稱缺漏，無法判定本機性（視同 cloud）"
        return "local", f"已確認為本機 {eng} 模型"
    return "unknown", "通用相容端點，無法排除轉送外部服務（視同 cloud）"


# ── Fingerprinting & candidate collection ───────────────────────────────────────


@dataclass
class DiscoveredModel:
    model_id: str
    role: str  # "chat" | "embedding" | "rerank" | "auxiliary"
    locality: str  # "local" | "remote" | "unknown"
    locality_reason: str
    loaded: bool = True
    vision: Optional[bool] = None
    ctx_tokens: Optional[int] = None
    digest: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)


@dataclass
class DiscoveredEndpoint:
    host: str
    port: int
    base_url: str
    engine_kind: str  # llamacpp | ollama | lmstudio | vllm | llama-swap | generic | non_llm | self | auth_required
    confidence: str  # high | medium | low
    score: int
    topology: str = "single"  # single | router | swap_proxy | remote_proxy
    is_sleeping: bool = False
    total_slots: int = 1
    build_info: str = ""
    models: List[DiscoveredModel] = field(default_factory=list)
    pid: Optional[int] = None
    safe_flags: Dict[str, Any] = field(default_factory=dict)
    reason: str = ""


def _valid_openai_models(obj: Any) -> Optional[List[Dict[str, Any]]]:
    if not isinstance(obj, dict) or obj.get("object") != "list":
        return None
    data = obj.get("data")
    if not isinstance(data, list) or not data:
        return None
    valid: List[Dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            return None
        mid = item.get("id")
        if not isinstance(mid, str) or not mid.strip():
            return None
        if item.get("object") not in (None, "model"):
            return None
        valid.append(item)
    return valid


def _infer_role(model_id: str, *, caps: Sequence[str] = (), flags: Optional[Dict[str, Any]] = None) -> str:
    low_caps = {str(c).lower() for c in caps}
    if "embedding" in low_caps and "completion" not in low_caps:
        return "embedding"
    if flags and (flags.get("embedding") or flags.get("embeddings")):
        return "embedding"
    if flags and flags.get("reranking"):
        return "rerank"
    low = (model_id or "").lower()
    if any(k in low for k in ("embed", "bge-", "e5-", "gte-", "nomic-embed", "minilm")):
        return "embedding"
    if "rerank" in low:
        return "rerank"
    return "chat"


def collect_candidates(
    *,
    configured_urls: Sequence[str] = (),
    extra_ports: Sequence[int] = (),
    self_ports: Sequence[int] = (),
    processes: Sequence[ProcessInfo] = (),
    env: Optional[Dict[str, str]] = None,
) -> List[Tuple[str, int]]:
    """Collect candidate `(host, port)` targets WITHOUT using process list as a port source (B3)."""
    src = os.environ if env is None else env
    excluded_ports = set(int(p) for p in self_ports if p)

    # Ports owned by managed runners (e.g. Ollama's internal llama-server --port 49545) are NEVER candidates (B3).
    managed_ports: set[int] = set()
    for p in processes:
        if is_managed_runner(p.exe_path, p.parent_names):
            managed_ports.update(p.listen_ports)

    seen: set[Tuple[str, int]] = set()
    ordered: List[Tuple[str, int]] = []

    def add(host: str, port: int) -> None:
        if port <= 0 or port > 65535 or port in excluded_ports or port in managed_ports:
            return
        pair = (host, int(port))
        if pair not in seen:
            seen.add(pair)
            ordered.append(pair)

    for url in configured_urls:
        parsed = parse_loopback_base_url(url)
        if parsed:
            add(*parsed)

    for env_key in ("OLLAMA_HOST", "OPENAI_BASE_URL"):
        raw = (src.get(env_key) or "").strip()
        if raw:
            if "://" not in raw:
                raw = "http://" + raw
            parsed = parse_loopback_base_url(raw)
            if parsed:
                add(*parsed)
    llama_port = (src.get("LLAMA_ARG_PORT") or "").strip()
    if llama_port.isdigit():
        add("127.0.0.1", int(llama_port))

    for port in COMMON_LOCAL_PORTS:
        add("127.0.0.1", port)
    for port in extra_ports:
        add("127.0.0.1", int(port))

    return ordered


def _match_process_for_port(port: int, processes: Sequence[ProcessInfo]) -> Optional[ProcessInfo]:
    for proc in processes:
        if port in proc.listen_ports:
            return proc
    return None


async def probe_endpoint(
    host: str,
    port: int,
    transport: ProbeTransport,
    *,
    processes: Sequence[ProcessInfo] = (),
) -> Optional[DiscoveredEndpoint]:
    """Run layered zero-side-effect GET fingerprinting on `(host, port)`.

    NEVER calls `/slots` (H1 verified: `/slots` resets llama.cpp sleep timer).
    """
    proc = _match_process_for_port(port, processes)
    if proc is not None and is_managed_runner(proc.exe_path, proc.parent_names):
        return None  # B3: never probe or adopt managed internal runners

    # L1: Decoy path to detect self / sibling / Vite proxy / catch-all SPA
    decoy_path = f"/__omnikeep_probe_{secrets.token_hex(8)}"
    decoy = await transport.get(host, port, decoy_path)
    if decoy is None:
        return None  # L0 unreachable

    nonce = decoy.header(INSTANCE_HEADER)
    if nonce:
        kind = "self" if nonce == INSTANCE_NONCE else "omnikeep_sibling"
        return DiscoveredEndpoint(
            host=host, port=port, base_url=f"http://{host}:{port}",
            engine_kind=kind, confidence="high", score=0,
            reason="偵測到 X-OmniKeep-Instance 標頭，排除自身或同類實例",
        )
    if 300 <= decoy.status_code < 400:
        return DiscoveredEndpoint(
            host=host, port=port, base_url=f"http://{host}:{port}",
            engine_kind="non_llm", confidence="high", score=0,
            reason="誘餌路徑回傳 3xx 轉址，判定非本機推理引擎",
        )
    catch_all = decoy.status_code == 200

    # L2: GET /v1/models
    models_resp = await transport.get(host, port, "/v1/models")
    if models_resp is not None and models_resp.header(INSTANCE_HEADER):
        return DiscoveredEndpoint(
            host=host, port=port, base_url=f"http://{host}:{port}",
            engine_kind="self", confidence="high", score=0,
            reason="代理回應包含 X-OmniKeep-Instance 標頭，排除自身",
        )

    if models_resp is not None and models_resp.status_code in (401, 403):
        err_json = models_resp.json_obj()
        if isinstance(err_json, dict) and ("error" in err_json or "detail" in err_json):
            return DiscoveredEndpoint(
                host=host, port=port, base_url=f"http://{host}:{port}",
                engine_kind="auth_required", confidence="medium", score=40,
                reason="端點回應 401/403，需要 API 金鑰",
            )

    openai_models = None
    if models_resp is not None and models_resp.status_code == 200:
        if "text/html" not in models_resp.header("content-type").lower():
            openai_models = _valid_openai_models(models_resp.json_obj())

    scores: Dict[str, int] = {"llamacpp": 0, "ollama": 0, "lmstudio": 0, "vllm": 0, "llama-swap": 0, "generic": 0}
    strong_hit: Dict[str, bool] = {k: False for k in scores}
    props_obj: Optional[Dict[str, Any]] = None
    ollama_tags: Optional[List[Dict[str, Any]]] = None
    lms_models: Optional[List[Dict[str, Any]]] = None
    swap_running = False

    if openai_models is not None:
        scores["generic"] += 40
        for item in openai_models:
            owned = str(item.get("owned_by") or "").lower()
            if owned == "llamacpp":
                scores["llamacpp"] += 30
                strong_hit["llamacpp"] = True
            elif owned == "vllm":
                scores["vllm"] += 40
                strong_hit["vllm"] = True
            elif "llama-swap" in owned:
                scores["llama-swap"] += 30
                strong_hit["llama-swap"] = True
            if isinstance(item.get("meta"), dict) and "n_ctx_train" in item["meta"]:
                scores["llamacpp"] += 10
            if isinstance(item.get("max_model_len"), int):
                scores["vllm"] += 20

    # L3: Engine-specific GET probes (prioritized by conventional port; never /slots!)
    if port == 11434 or openai_models is not None:
        ver = await transport.get(host, port, "/api/version")
        if ver and ver.status_code == 200:
            vjson = ver.json_obj()
            if isinstance(vjson, dict) and isinstance(vjson.get("version"), str):
                scores["ollama"] += 40
                strong_hit["ollama"] = True
        tags = await transport.get(host, port, "/api/tags")
        if tags and tags.status_code == 200:
            tjson = tags.json_obj()
            if isinstance(tjson, dict) and isinstance(tjson.get("models"), list):
                items = tjson["models"]
                if not items or (isinstance(items[0], dict) and "name" in items[0]):
                    ollama_tags = [m for m in items if isinstance(m, dict)]
                    scores["ollama"] += 35
                    strong_hit["ollama"] = True

    if scores["ollama"] < 70:
        props = await transport.get(host, port, "/props")
        if props and props.status_code == 200 and "text/html" not in props.header("content-type").lower():
            pjson = props.json_obj()
            if isinstance(pjson, dict) and isinstance(pjson.get("default_generation_settings"), dict) and isinstance(pjson.get("total_slots"), int):
                props_obj = pjson
                scores["llamacpp"] += 55
                strong_hit["llamacpp"] = True
                if isinstance(pjson.get("build_info"), str):
                    scores["llamacpp"] += 10
        if scores["llamacpp"] >= 50:
            health = await transport.get(host, port, "/health")
            if health and health.status_code in (200, 503):
                hjson = health.json_obj()
                if isinstance(hjson, dict) and (hjson.get("status") == "ok" or isinstance(hjson.get("error"), dict)):
                    scores["llamacpp"] += 15

    if scores["ollama"] < 70 and scores["llamacpp"] < 70:
        lms = await transport.get(host, port, "/api/v0/models")
        if lms and lms.status_code == 200:
            ljson = lms.json_obj()
            data = ljson.get("data") if isinstance(ljson, dict) else None
            if isinstance(data, list) and data and isinstance(data[0], dict) and data[0].get("type") in ("llm", "vlm", "embeddings"):
                lms_models = data
                scores["lmstudio"] += 70
                strong_hit["lmstudio"] = True

    if scores["ollama"] < 70 and scores["llamacpp"] < 70 and scores["lmstudio"] < 70:
        run_r = await transport.get(host, port, "/running")
        if run_r and run_r.status_code == 200:
            rjson = run_r.json_obj()
            if isinstance(rjson, dict) and isinstance(rjson.get("running"), list):
                swap_running = True
                scores["llama-swap"] += 45
                strong_hit["llama-swap"] = True

    # Process table bonus (not a standalone trigger)
    if proc is not None:
        if "llama-server" in proc.name:
            scores["llamacpp"] += 30
        elif "ollama" in proc.name:
            scores["ollama"] += 30
        elif "llama-swap" in proc.name:
            scores["llama-swap"] += 30
        elif "vllm" in proc.name:
            scores["vllm"] += 30

    # Decide engine kind
    known_candidates = [
        (k, s) for k, s in scores.items()
        if k != "generic" and s >= 70 and strong_hit[k]
    ]
    known_candidates.sort(key=lambda kv: -kv[1])

    if known_candidates:
        engine_kind, best_score = known_candidates[0]
        confidence = "high"
    elif scores["generic"] >= 40 and not (catch_all and openai_models is None):
        engine_kind, best_score = "generic", scores["generic"]
        confidence = "medium"
    else:
        return DiscoveredEndpoint(
            host=host, port=port, base_url=f"http://{host}:{port}",
            engine_kind="non_llm", confidence="high", score=0,
            reason="未達任一推理引擎指紋門檻",
        )

    topology = "single"
    if engine_kind == "ollama" or engine_kind == "lmstudio":
        topology = "router"
    elif engine_kind == "llama-swap" or swap_running:
        topology = "swap_proxy"
    elif engine_kind == "generic":
        topology = "remote_proxy"

    base_url = f"http://{host}:{port}" if engine_kind == "ollama" else f"http://{host}:{port}/v1"
    is_sleeping = bool(props_obj.get("is_sleeping")) if props_obj else False
    total_slots = int(props_obj.get("total_slots") or 1) if props_obj else 1
    build_info = str(props_obj.get("build_info") or "") if props_obj else ""
    safe_flags = dict(proc.safe_flags) if proc else {}

    discovered_models: List[DiscoveredModel] = []
    if engine_kind == "ollama" and ollama_tags is not None:
        ps_resp = await transport.get(host, port, "/api/ps")
        loaded_names: set[str] = set()
        if ps_resp and ps_resp.status_code == 200:
            ps_json = ps_resp.json_obj()
            if isinstance(ps_json, dict) and isinstance(ps_json.get("models"), list):
                loaded_names = {str(m.get("name") or "") for m in ps_json["models"] if isinstance(m, dict)}
        for m in ollama_tags:
            mid = str(m.get("name") or m.get("model") or "").strip()
            if not mid:
                continue
            loc, loc_reason = classify_model_locality(base_url, engine_kind, mid, model_meta=m, topology=topology)
            discovered_models.append(DiscoveredModel(
                model_id=mid,
                role=_infer_role(mid),
                locality=loc,
                locality_reason=loc_reason,
                loaded=(mid in loaded_names),
                digest=str(m.get("digest") or ""),
                meta=m,
            ))
    elif engine_kind == "lmstudio" and lms_models is not None:
        for m in lms_models:
            mid = str(m.get("id") or "").strip()
            if not mid:
                continue
            mtype = str(m.get("type") or "")
            role = "embedding" if mtype == "embeddings" else "chat"
            loc, loc_reason = classify_model_locality(base_url, engine_kind, mid, model_meta=m, topology=topology)
            discovered_models.append(DiscoveredModel(
                model_id=mid,
                role=role,
                locality=loc,
                locality_reason=loc_reason,
                loaded=(m.get("state") == "loaded"),
                vision=(mtype == "vlm"),
                ctx_tokens=m.get("loaded_context_length") or m.get("max_context_length"),
                meta=m,
            ))
    elif openai_models is not None:
        modalities = (props_obj.get("modalities") or {}) if props_obj else {}
        dgs = (props_obj.get("default_generation_settings") or {}) if props_obj else {}
        ctx_slot = dgs.get("n_ctx") if isinstance(dgs.get("n_ctx"), int) else None
        has_vision = True if (modalities.get("vision") or safe_flags.get("mmproj")) else (False if props_obj else None)
        for m in openai_models:
            mid = str(m.get("id") or "").strip()
            if not mid:
                continue
            loc, loc_reason = classify_model_locality(base_url, engine_kind, mid, model_meta=m, topology=topology)
            discovered_models.append(DiscoveredModel(
                model_id=mid,
                role=_infer_role(mid, flags=safe_flags),
                locality=loc,
                locality_reason=loc_reason,
                loaded=True,
                vision=has_vision,
                ctx_tokens=ctx_slot or m.get("max_model_len"),
                meta=m,
            ))

    return DiscoveredEndpoint(
        host=host,
        port=port,
        base_url=base_url,
        engine_kind=engine_kind,
        confidence=confidence,
        score=best_score,
        topology=topology,
        is_sleeping=is_sleeping,
        total_slots=max(1, total_slots),
        build_info=build_info,
        models=discovered_models,
        pid=proc.pid if proc else None,
        safe_flags=safe_flags,
        reason=f"指紋命中 {engine_kind}（score={best_score}）",
    )
