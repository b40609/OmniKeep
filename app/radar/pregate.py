"""Embedding-assisted pre-gate and interest-corpus scoring for the radar.

Zero LLM cost: compares incoming radar candidates against the owner's active
collection vectors (manual saves, stars, and positive swipes) weighted by
recency, combined with source-tier priors and keyword weights.

Space discipline: vectors from different embedding models never mix. When the
live embedding runner is unavailable or returns a fallback model that differs
from the corpus model, embedding scoring degrades cleanly to None so keyword
and tier scoring still run uninterrupted.
"""

from __future__ import annotations

import logging
import math
import sqlite3
import struct
from contextlib import closing
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Union
from urllib.parse import urlsplit

import numpy as np

from app import outbound
from app.database import get_db_connection, get_interest_profile
from app.vector import (
    LOCAL_EMBEDDING_MODEL,
    generate_embedding_with_model,
    generate_embeddings_batch,
    target_embedding_model,
)

logger = logging.getLogger("omnikeep.radar.pregate")

# Shared tier multipliers (official first-party > curated/personal > aggregator)
TIER_MULTIPLIERS: Dict[int, float] = {1: 1.25, 2: 1.0, 3: 0.75}

# Recency-weighted top-k similarity parameters
CORPUS_LIMIT = 500
TOPK_SIMILAR = 5
EMBEDDING_PREGATE_WEIGHT = 2.0
EMBEDDING_RANK_WEIGHT = 1.0
MAX_EMBED_CANDIDATES = 160

# Multi-tenant hosts whose domain alone cannot identify a single radar source
_GENERIC_HOSTS = frozenset({
    "github.com",
    "youtube.com",
    "youtu.be",
    "x.com",
    "twitter.com",
    "t.co",
    "medium.com",
    "substack.com",
    "reddit.com",
})


@dataclass(frozen=True)
class InterestCorpus:
    """Normalized vectors of the owner's active collection, ordered newest first."""

    model: str
    dim: int
    vectors: np.ndarray  # shape (N, dim), L2-normalized float32
    weights: np.ndarray  # shape (N,), recency decay 1 / (1 + log10(rank))
    item_ids: List[str]
    source: str = "library"

    @property
    def size(self) -> int:
        return len(self.item_ids)

    def batch_similarities(
        self,
        vecs: Sequence[Union[Sequence[float], np.ndarray]],
        top_k: int = TOPK_SIMILAR,
        exclude_ids: Optional[Sequence[Optional[str]]] = None,
    ) -> List[float]:
        """Top-k recency-weighted cosine similarity for each vector in `vecs`.

        When `exclude_ids` is provided (same length as `vecs`), any corpus entry
        matching a row's id is masked out so a starred/swiped radar item never
        inflates its score by comparing against itself.
        """
        if not vecs or self.size == 0:
            return [0.0] * len(vecs)

        valid_indices: List[int] = []
        valid_rows: List[np.ndarray] = []
        for idx, raw_vec in enumerate(vecs):
            if len(raw_vec) != self.dim:
                continue
            arr = np.asarray(raw_vec, dtype=np.float32)
            norm = float(np.linalg.norm(arr))
            if norm <= 1e-9:
                continue
            valid_indices.append(idx)
            valid_rows.append(arr / norm)

        scores = [0.0] * len(vecs)
        if not valid_rows:
            return scores

        cand_mat = np.stack(valid_rows)  # (M, dim)
        sim_mat = cand_mat @ self.vectors.T  # (M, N)
        id_to_col = {iid: col for col, iid in enumerate(self.item_ids)} if exclude_ids is not None else {}

        for row_pos, orig_idx in enumerate(valid_indices):
            row_sims = sim_mat[row_pos]
            excl_col: Optional[int] = None
            if exclude_ids is not None and orig_idx < len(exclude_ids):
                excl_id = exclude_ids[orig_idx]
                if excl_id is not None:
                    excl_col = id_to_col.get(excl_id)
            if excl_col is not None:
                if self.size <= 1:
                    scores[orig_idx] = 0.0
                    continue
                mask = np.ones(self.size, dtype=bool)
                mask[excl_col] = False
                eff_sims = row_sims[mask]
                eff_weights = self.weights[mask]
            else:
                eff_sims = row_sims
                eff_weights = self.weights

            eff_size = len(eff_sims)
            k = max(1, min(int(top_k), eff_size))
            if k < eff_size:
                top_idx = np.argpartition(eff_sims, -k)[-k:]
            else:
                top_idx = np.arange(eff_size)
            top_s = eff_sims[top_idx]
            top_w = eff_weights[top_idx]
            w_sum = float(np.sum(top_w))
            wavg = float(np.sum(top_s * top_w) / w_sum) if w_sum > 1e-9 else 0.0
            scores[orig_idx] = round(max(0.0, min(1.0, wavg)), 4)

        return scores

    def similarity(self, vec: Sequence[float], top_k: int = TOPK_SIMILAR) -> float:
        return self.batch_similarities([vec], top_k=top_k)[0]


def _unpack_normalized(blob: bytes, dim: int) -> Optional[np.ndarray]:
    if dim <= 0 or not blob or len(blob) != dim * 4:
        return None
    try:
        arr = np.asarray(struct.unpack(f"{dim}f", blob), dtype=np.float32)
    except (struct.error, ValueError, TypeError):
        return None
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-9:
        return None
    return arr / norm


def _load_corpus_rows(conn: Any, model: str, limit: int) -> List[Any]:
    return conn.execute(
        """
        SELECT i.id, e.embedding, e.dim
        FROM items i
        JOIN item_embeddings e ON e.item_id = i.id
        WHERE (
            i.origin = 'manual'
            OR i.is_starred = 1
            OR EXISTS (
                SELECT 1 FROM behavior_events b
                WHERE b.item_id = i.id AND b.event_type IN ('swipe_up', 'swipe_star')
            )
        )
          AND i.archived_at IS NULL
          AND i.analysis_status = 'done'
          AND COALESCE(i.category_name, '') != '隔離區'
          AND e.model = ?
        ORDER BY i.created_at DESC
        LIMIT ?
        """,
        (model, int(limit)),
    ).fetchall()


def load_interest_corpus(
    model: Optional[str] = None,
    limit: int = CORPUS_LIMIT,
    conn: Optional[Any] = None,
) -> Optional[InterestCorpus]:
    """Load the owner's active interest vectors from SQLite (same model space only)."""
    chosen_model = model or target_embedding_model()
    try:
        if conn is not None:
            rows = _load_corpus_rows(conn, chosen_model, limit)
        else:
            with closing(get_db_connection()) as local_conn:
                rows = _load_corpus_rows(local_conn, chosen_model, limit)
    except (sqlite3.Error, ValueError, TypeError) as e:
        logger.debug("[Radar:Pregate] Could not load interest corpus: %s", e)
        return None

    if not rows:
        return None

    vecs: List[np.ndarray] = []
    weights: List[float] = []
    item_ids: List[str] = []
    expected_dim: Optional[int] = None

    for row in rows:
        row_id = row[0]
        blob = row[1]
        dim = int(row[2])
        if expected_dim is None:
            expected_dim = dim
        elif dim != expected_dim:
            continue
        arr = _unpack_normalized(blob, dim)
        if arr is None:
            continue
        rank = len(vecs) + 1
        vecs.append(arr)
        weights.append(1.0 / (1.0 + math.log10(rank)))
        item_ids.append(str(row_id))

    if not vecs or expected_dim is None:
        return None

    return InterestCorpus(
        model=chosen_model,
        dim=expected_dim,
        vectors=np.stack(vecs),
        weights=np.asarray(weights, dtype=np.float32),
        item_ids=item_ids,
        source="library",
    )


async def load_interest_corpus_async(
    model: Optional[str] = None,
    limit: int = CORPUS_LIMIT,
) -> Optional[InterestCorpus]:
    """Load the interest corpus from SQLite, falling back to the free-text interest profile."""
    corpus = load_interest_corpus(model=model, limit=limit)
    if corpus is not None:
        return corpus

    try:
        profile = (get_interest_profile() or "").strip()
    except (sqlite3.Error, RuntimeError):
        profile = ""
    if not profile:
        return None

    vec, actual_model = await outbound.run(outbound.Source("已啟用雷達的興趣設定"), generate_embedding_with_model, profile, is_query=False)
    expected_model = model or target_embedding_model()
    if actual_model == LOCAL_EMBEDDING_MODEL and expected_model != LOCAL_EMBEDDING_MODEL:
        logger.debug("[Radar:Pregate] Skipping profile anchor: real embedding model %s unavailable", expected_model)
        return None
    if model is not None and actual_model != model:
        return None

    arr = np.asarray(vec, dtype=np.float32)
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-9:
        return None
    arr = arr / norm
    return InterestCorpus(
        model=actual_model,
        dim=len(vec),
        vectors=arr.reshape(1, -1),
        weights=np.asarray([1.0], dtype=np.float32),
        item_ids=["__interest_profile__"],
        source="profile",
    )


async def score_candidates_with_embeddings(
    texts: Sequence[str],
    corpus: Optional[InterestCorpus],
) -> List[Optional[float]]:
    """Batch-embed candidate texts and compute similarities against `corpus`.

    Returns a list of None (same length as `texts`) whenever `corpus` is absent
    or the live runner returned vectors from a different model space.
    """
    if corpus is None or not texts:
        return [None] * len(texts)

    import httpx

    try:
        vecs, actual_model = await outbound.run(outbound.Source("公開雷達候選"), generate_embeddings_batch, list(texts), is_query=False)
    except (httpx.HTTPError, httpx.InvalidURL, OSError, RuntimeError, ValueError, TypeError, AttributeError) as e:
        logger.warning("[Radar:Pregate] Candidate batch embedding failed, degrading to keyword+tier: %s", e)
        return [None] * len(texts)

    if actual_model != corpus.model:
        logger.warning(
            "[Radar:Pregate] Embedding model mismatch (got %r, corpus %r); skipping embedding boost",
            actual_model,
            corpus.model,
        )
        return [None] * len(texts)

    return list(corpus.batch_similarities(vecs))


def score_stored_items_with_corpus(
    item_ids: Sequence[str],
    corpus: Optional[InterestCorpus],
    conn: Optional[Any] = None,
) -> Dict[str, float]:
    """Score already-stored items using their persisted vectors (zero Ollama calls)."""
    if corpus is None or not item_ids:
        return {}

    unique_ids = list(dict.fromkeys(str(i) for i in item_ids if i))
    if not unique_ids:
        return {}

    rows: List[Any] = []
    chunk_size = 400

    def _query(active_conn: Any) -> None:
        for start in range(0, len(unique_ids), chunk_size):
            chunk = unique_ids[start:start + chunk_size]
            placeholders = ",".join("?" * len(chunk))
            rows.extend(
                active_conn.execute(
                    f"SELECT item_id, embedding, dim FROM item_embeddings "
                    f"WHERE model = ? AND item_id IN ({placeholders})",
                    (corpus.model, *chunk),
                ).fetchall()
            )

    try:
        if conn is not None:
            _query(conn)
        else:
            with closing(get_db_connection()) as local_conn:
                _query(local_conn)
    except (sqlite3.Error, ValueError, TypeError) as e:
        logger.debug("[Radar:Pregate] Could not score stored items: %s", e)
        return {}

    matched_ids: List[str] = []
    matched_vecs: List[np.ndarray] = []
    for row in rows:
        dim = int(row[2])
        if dim != corpus.dim:
            continue
        arr = _unpack_normalized(row[1], dim)
        if arr is None:
            continue
        matched_ids.append(str(row[0]))
        matched_vecs.append(arr)

    if not matched_vecs:
        return {}

    sims = corpus.batch_similarities(matched_vecs, exclude_ids=matched_ids)
    return dict(zip(matched_ids, sims, strict=True))


def combine_pregate_score(
    keyword_score: float,
    tier: int = 2,
    embedding_sim: Optional[float] = None,
) -> float:
    """Combine keyword pre-gate score, embedding similarity, and source tier prior."""
    if keyword_score <= -100.0:
        return -999.0
    tier_mult = TIER_MULTIPLIERS.get(int(tier), 1.0)
    emb_bonus = 0.0
    if embedding_sim is not None:
        clamped = max(0.0, min(1.0, float(embedding_sim)))
        emb_bonus = EMBEDDING_PREGATE_WEIGHT * clamped
    return round((float(keyword_score) + emb_bonus) * tier_mult, 3)


def _github_repo_key(url: str) -> Optional[str]:
    parsed = urlsplit(url or "")
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host != "github.com":
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        return None
    return f"{parts[0].lower()}/{parts[1].lower()}"


def _normalized_host(url: str) -> str:
    return (urlsplit(url or "").hostname or "").lower().removeprefix("www.")


def infer_source_tier(url: str, sources: Sequence[Dict[str, Any]], default: int = 2) -> int:
    """Infer a pending stub's source tier from active radar sources when not in this feed fetch."""
    if not url or not sources:
        return default

    gh_repo = _github_repo_key(url)
    host = _normalized_host(url)
    matched_tiers: List[int] = []

    for src in sources:
        src_url = str(src.get("url") or "")
        src_tier = int(src.get("tier") or default)
        if gh_repo:
            if _github_repo_key(src_url) == gh_repo:
                matched_tiers.append(src_tier)
            continue
        if host and host not in _GENERIC_HOSTS and _normalized_host(src_url) == host:
            matched_tiers.append(src_tier)

    return min(matched_tiers) if matched_tiers else default
