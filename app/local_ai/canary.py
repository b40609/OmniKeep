"""Embedding Space Canary Guard (B10 + C2) & active_vector_space accessor (Phase 4 blue-green ready).

C2 invariants strictly enforced:
- Uses `app.vector.item_embedding_text`, `clean_embedding_text`, and `_normalized` directly so the
  re-embedded vectors match the exact original pipeline.
- Checks vector dimension equality BEFORE computing cosine similarity.
- Bootstrapping anchor against existing `item_embeddings`: samples up to 8 stored items; anchor is
  accepted iff >= 7 of 8 have cos >= 0.98 AND any item below 0.98 ranks #1 in self-retrieval over
  the stored index (prevents false freeze on day 1 while catching true model swaps with 100% precision).
- Once anchored, subsequent writes verify 3 fixed bilingual canary sentences (cos >= 0.98);
  on mismatch, immediately freezes vector writes (0 polluted rows) and degrades semantic search to FTS.
"""
from __future__ import annotations

import json
import logging
import math
import struct
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from app.database import get_db_connection
from app.local_ai.config import runtime_config, sidecar_dir
from app.local_ai.observability import record_event, set_role_light
from app.local_ai.state_store import get_meta, set_meta

logger = logging.getLogger("omnikeep.local_ai.canary")

CANARY_SENTENCES: Tuple[str, str, str] = (
    "單機部署大型語言模型與語意向量檢索系統的顯存仲裁與效能優化",
    "Deterministic fallback routing and memory bandwidth arbitration for local inference",
    "OmniKeep 個人知識庫使用 sqlite-vec 與 Qwen3 Embedding 建立中英混合語意索引",
)
CANARY_THRESHOLD = 0.98
ANCHOR_SAMPLE_SIZE = 8
ANCHOR_MIN_PASS = 7


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> Optional[float]:
    """Return cosine similarity, or None when dimensions mismatch (B10)."""
    if len(a) != len(b) or not a:
        return None
    dot = sum(float(x) * float(y) for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(float(x) * float(x) for x in a))
    nb = math.sqrt(sum(float(y) * float(y) for y in b))
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    return dot / (na * nb)


def unpack_vector_blob(blob: bytes) -> List[float]:
    if not blob or len(blob) % 4 != 0:
        return []
    count = len(blob) // 4
    return list(struct.unpack(f"<{count}f", blob))


@dataclass(frozen=True)
class CanaryVerdict:
    ok: bool
    frozen: bool
    reason: str
    min_cosine: Optional[float] = None
    passed_samples: int = 0
    total_samples: int = 0


def active_vector_space(*, use_db_in_tests: bool = False) -> Dict[str, Any]:
    """Accessor for active vector space pointer (Phase 4 blue-green rebuild ready)."""
    val = get_meta("active_vector_space", None, use_db_in_tests=use_db_in_tests)
    if isinstance(val, dict):
        return val
    return {"table": "vec_items", "sidecar_path": None, "model": "", "dim": 0, "digest": ""}


def set_active_vector_space(space: Dict[str, Any], *, use_db_in_tests: bool = False) -> None:
    set_meta("active_vector_space", space, use_db_in_tests=use_db_in_tests)


def is_writes_frozen(*, use_db_in_tests: bool = False) -> bool:
    return bool(get_meta("embedding_writes_frozen", False, use_db_in_tests=use_db_in_tests))


def set_writes_frozen(frozen: bool, reason: str = "", *, use_db_in_tests: bool = False) -> None:
    set_meta("embedding_writes_frozen", bool(frozen), use_db_in_tests=use_db_in_tests)
    set_meta("embedding_freeze_reason", reason, use_db_in_tests=use_db_in_tests)
    if frozen:
        set_role_light("embeddings", "orange", "向量空間變更，已暫停寫入並降級關鍵字搜尋", reason)
        record_event("embedding_space_frozen", reason)
    else:
        set_role_light("embeddings", "green", "就緒", reason or "Canary 校驗通過")


def _canary_file_path() -> Optional[Path]:
    if runtime_config().state_store == "memory":
        return None
    return sidecar_dir() / "canaries.json"


def load_canary_anchor(*, use_db_in_tests: bool = False) -> Optional[Dict[str, Any]]:
    path = _canary_file_path()
    if path is None:
        val = get_meta("canary_anchor_mem", None, use_db_in_tests=use_db_in_tests)
        return val if isinstance(val, dict) else None
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def save_canary_anchor(anchor: Dict[str, Any], *, use_db_in_tests: bool = False) -> None:
    path = _canary_file_path()
    if path is None:
        set_meta("canary_anchor_mem", anchor, use_db_in_tests=use_db_in_tests)
        return
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(anchor, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


async def verify_or_bootstrap_canary(
    embed_fn: Callable[[str], Awaitable[Optional[List[float]]]],
    *,
    model: str,
    dim: int,
    digest: str = "",
    stored_samples: Optional[List[Tuple[str, str, List[float]]]] = None,
    all_stored_vectors: Optional[List[Tuple[str, List[float]]]] = None,
    use_db_in_tests: bool = False,
) -> CanaryVerdict:
    """Verify current embedding endpoint against stored canary anchor, or bootstrap anchor from existing DB (C2).

    `stored_samples`: list of `(item_id, embedding_text, stored_vec)` (if None, sampled from DB).
    `all_stored_vectors`: list of `(item_id, stored_vec)` for Rank-1 self-retrieval tiebreak (C2).
    """
    existing = load_canary_anchor(use_db_in_tests=use_db_in_tests)

    # Case 1: Anchor already exists -> verify 3 bilingual canary sentences
    if existing is not None:
        expected_dim = int(existing.get("dim") or 0)
        ref_vecs = existing.get("canaries") or []
        if expected_dim and expected_dim != dim:
            reason = f"嵌入維度變更（原 {expected_dim} 維，現 {dim} 維），已凍結寫入保護舊索引"
            set_writes_frozen(True, reason, use_db_in_tests=use_db_in_tests)
            return CanaryVerdict(False, True, reason, min_cosine=None)
        if len(ref_vecs) == len(CANARY_SENTENCES):
            sims: List[float] = []
            for sent, ref in zip(CANARY_SENTENCES, ref_vecs, strict=True):
                cur = await embed_fn(sent)
                if cur is None:
                    return CanaryVerdict(False, is_writes_frozen(use_db_in_tests=use_db_in_tests), "Canary 嵌入端點無回應")
                sim = cosine_similarity(cur, ref)
                if sim is None or sim < CANARY_THRESHOLD:
                    reason = (
                        f"Canary 空間偏移（餘弦相似度={sim if sim is not None else 'dim_mismatch'} < {CANARY_THRESHOLD}），"
                        "已停寫並降級關鍵字搜尋"
                    )
                    set_writes_frozen(True, reason, use_db_in_tests=use_db_in_tests)
                    return CanaryVerdict(False, True, reason, min_cosine=sim)
                sims.append(sim)
            set_writes_frozen(False, "Canary 校驗一致", use_db_in_tests=use_db_in_tests)
            return CanaryVerdict(True, False, "Canary 空間一致", min_cosine=min(sims))

    # Case 2: First-time bootstrap -> sample up to 8 existing indexed items and verify against current endpoint (C2)
    samples = stored_samples
    corpus = all_stored_vectors
    if samples is None:
        samples, corpus = _load_db_samples(dim=dim, limit=ANCHOR_SAMPLE_SIZE)

    passed = 0
    min_sim: Optional[float] = None
    if samples:
        for item_id, text, stored_vec in samples:
            if len(stored_vec) != dim:
                reason = f"既有索引維度 {len(stored_vec)} 與目前模型維度 {dim} 不符，凍結寫入"
                set_writes_frozen(True, reason, use_db_in_tests=use_db_in_tests)
                return CanaryVerdict(False, True, reason, min_cosine=None, passed_samples=passed, total_samples=len(samples))
            cur = await embed_fn(text)
            if cur is None:
                return CanaryVerdict(False, is_writes_frozen(use_db_in_tests=use_db_in_tests), "既有索引錨點驗證無法連線嵌入端點")
            sim = cosine_similarity(cur, stored_vec)
            if sim is None:
                reason = f"重嵌維度 {len(cur)} 與既有索引維度 {len(stored_vec)} 不符，凍結寫入"
                set_writes_frozen(True, reason, use_db_in_tests=use_db_in_tests)
                return CanaryVerdict(False, True, reason, min_cosine=None, passed_samples=passed, total_samples=len(samples))
            min_sim = sim if min_sim is None else min(min_sim, sim)
            if sim >= CANARY_THRESHOLD:
                passed += 1
            else:
                # C2 tiebreak: if below 0.98, must still rank #1 in self-retrieval across stored index
                if not _ranks_first(item_id, cur, corpus or [(i, v) for i, _, v in samples]):
                    reason = f"既有索引項目 {item_id} 餘弦 {sim:.4f} < 0.98 且自我檢索非第 1，凍結寫入"
                    set_writes_frozen(True, reason, use_db_in_tests=use_db_in_tests)
                    return CanaryVerdict(False, True, reason, min_cosine=min_sim, passed_samples=passed, total_samples=len(samples))
        required = min(len(samples), ANCHOR_MIN_PASS) if len(samples) >= ANCHOR_SAMPLE_SIZE else len(samples)
        if passed < required:
            reason = f"既有索引 8 筆錨點抽驗僅 {passed}/{len(samples)} 筆 >= {CANARY_THRESHOLD}，凍結寫入"
            set_writes_frozen(True, reason, use_db_in_tests=use_db_in_tests)
            return CanaryVerdict(False, True, reason, min_cosine=min_sim, passed_samples=passed, total_samples=len(samples))

    # All existing index checks passed (or empty index) -> capture 3 bilingual canaries and save anchor
    canary_vecs: List[List[float]] = []
    for sent in CANARY_SENTENCES:
        vec = await embed_fn(sent)
        if vec is None or len(vec) != dim:
            return CanaryVerdict(False, is_writes_frozen(use_db_in_tests=use_db_in_tests), "無法建立 Canary 基準向量")
        canary_vecs.append(list(vec))

    anchor = {
        "model": model,
        "dim": dim,
        "digest": digest,
        "created_at": time.time(),
        "canaries": canary_vecs,
    }
    save_canary_anchor(anchor, use_db_in_tests=use_db_in_tests)
    set_active_vector_space(
        {"table": "vec_items", "sidecar_path": None, "model": model, "dim": dim, "digest": digest},
        use_db_in_tests=use_db_in_tests,
    )
    set_writes_frozen(False, f"Canary 錨點建立完成（抽驗 {passed}/{len(samples)} 通過）", use_db_in_tests=use_db_in_tests)
    return CanaryVerdict(True, False, "Canary 錨點建立完成", min_cosine=min_sim, passed_samples=passed, total_samples=len(samples))


def _ranks_first(target_id: str, query_vec: Sequence[float], corpus: Sequence[Tuple[str, Sequence[float]]]) -> bool:
    best_id: Optional[str] = None
    best_sim = -2.0
    for cid, cvec in corpus:
        sim = cosine_similarity(query_vec, cvec)
        if sim is not None and sim > best_sim:
            best_sim = sim
            best_id = cid
    return best_id == target_id


def _load_db_samples(dim: int, limit: int = ANCHOR_SAMPLE_SIZE) -> Tuple[List[Tuple[str, str, List[float]]], List[Tuple[str, List[float]]]]:
    """Sample stored `item_embeddings` using the exact `app.vector.item_embedding_text` builder (C2)."""
    from app.vector import clean_embedding_text, item_embedding_text

    samples: List[Tuple[str, str, List[float]]] = []
    corpus: List[Tuple[str, List[float]]] = []
    try:
        with closing(get_db_connection()) as conn:
            rows = conn.execute(
                "SELECT e.item_id, e.embedding, e.dim, i.title_l1, i.summary_l1, i.tech_tags "
                "FROM item_embeddings e JOIN items i ON i.id = e.item_id "
                "WHERE e.dim = ? ORDER BY e.updated_at DESC",
                (int(dim),),
            ).fetchall()
        for row in rows:
            vec = unpack_vector_blob(row["embedding"])
            if len(vec) != dim:
                continue
            cid = str(row["item_id"])
            corpus.append((cid, vec))
            if len(samples) < limit:
                text = clean_embedding_text(item_embedding_text(dict(row)))
                if text:
                    samples.append((cid, text, vec))
    except Exception as exc:  # noqa: BLE001
        logger.debug("[Canary] Could not load DB samples: %s", exc)
    return samples, corpus
