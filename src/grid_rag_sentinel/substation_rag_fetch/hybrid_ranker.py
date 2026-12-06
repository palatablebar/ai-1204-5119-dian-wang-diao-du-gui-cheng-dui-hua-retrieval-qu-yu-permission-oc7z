"""Hybrid BM25 + switching-concept vector RRF ranker."""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from collections import Counter
from typing import Mapping, Sequence

from grid_rag_sentinel.dispatch_turn_parser.contracts import ResolvedDispatchQuery
from grid_rag_sentinel.protocol_chain_store.contracts import ProtocolRevision
from grid_rag_sentinel.region_clearance_gate.contracts import PrunedCorpusResult

from .contracts import RetrievedClauseHit, RetrievalResult
from .station_context import (
    CONTEXT_OTHER_STATION,
    CONTEXT_TIER,
    CONTEXT_VOLTAGE_MISMATCH,
    StationContext,
    build_station_context,
)

# Semantic switching concept clusters used for dense terminology vector projection.
SWITCHING_CONCEPT_CLUSTERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("bus_cold_maintenance", ("冷备用", "转检修", "检修", "母线", "Ⅰ母", "Ⅱ母", "倒闸")),
    ("grounding_verify", ("接地刀闸", "验电", "双人验电", "无电压", "合接地")),
    ("secondary_protection", ("电压互感器", "二次空开", "母差保护", "互联压板", "保护压板", "定值区")),
    ("transformer_neutral", ("主变", "中性点", "零序", "空载主变", "5021断路器")),
    ("loop_closing_sync", ("合环", "解列", "倒负荷", "电压差", "相角差", "潮流", "同期")),
    ("tie_line_parallel", ("联络线", "准同期", "频差", "并列", "苏沪", "环网")),
    ("bypass_operation", ("旁路", "旁路代路", "母联断路器", "控制电源", "冷倒")),
    ("blackstart_uhv", ("黑启动", "特高压", "直流", "闭锁", "抽水蓄能", "跨区失压")),
    ("one_key_control", ("一键顺控", "姿态传感器", "视频双确认", "双确认", "远方")),
    ("dispatch_ticket", ("操作票", "电子操作票", "口头回报", "值班调度员", "指令")),
    ("stability_recloser", ("重合闸", "稳控", "切机", "备自投", "断面", "限额")),
    ("voltage_500kv", ("500kv", "500千伏", "超高压")),
    ("voltage_220kv", ("220kv", "220千伏")),
    ("voltage_1000kv", ("1000kv", "特高压")),
)

HASH_VECTOR_DIM = 32


def sanitize_finite_score(value: float, fallback: float = 0.0) -> float:
    """Replace NaN or infinite scores with a safe finite fallback."""
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(numeric):
        return fallback
    return numeric


def stable_softmax_weights(
    scores: Sequence[float], temperature: float = 1.0
) -> tuple[float, ...]:
    """Compute numerically stable softmax via max-shift log-sum-exp."""
    if not scores:
        return ()
    temp = sanitize_finite_score(temperature, fallback=1.0)
    if temp <= 1e-9:
        temp = 1.0
    cleaned = [sanitize_finite_score(val, fallback=0.0) for val in scores]
    scaled = [val / temp for val in cleaned]
    max_val = max(scaled)
    min_val = min(scaled)
    if abs(max_val - min_val) <= 1e-12:
        uniform = 1.0 / len(cleaned)
        return tuple(uniform for _ in cleaned)
    shifted = [max(-700.0, min(0.0, val - max_val)) for val in scaled]
    exps = [math.exp(val) for val in shifted]
    denom = sum(exps)
    if not math.isfinite(denom) or denom <= 1e-18:
        uniform = 1.0 / len(cleaned)
        return tuple(uniform for _ in cleaned)
    return tuple(val / denom for val in exps)


def safe_minmax_normalize(values: Sequence[float]) -> tuple[float, ...]:
    """Scale values to [0, 1] safely even when variance is zero or inputs contain NaN."""
    if not values:
        return ()
    cleaned = [sanitize_finite_score(v, fallback=0.0) for v in values]
    lo = min(cleaned)
    hi = max(cleaned)
    span = hi - lo
    if not math.isfinite(span) or span <= 1e-12:
        return tuple(1.0 if v > 0.0 else 0.0 for v in cleaned)
    return tuple(max(0.0, min(1.0, (v - lo) / span)) for v in cleaned)


def _tokenize_for_index(text: str) -> list[str]:
    norm = unicodedata.normalize("NFKC", text).lower()
    tokens: list[str] = []
    for _, terms in SWITCHING_CONCEPT_CLUSTERS:
        for term in terms:
            if term in norm:
                tokens.append(term)
    for match in re.finditer(r"[a-z0-9]+(?:kv|hz)?", norm):
        tokens.append(match.group(0))
    for seg in re.findall(r"[\u4e00-\u9fff]+", norm):
        if len(seg) <= 1:
            continue
        for idx in range(len(seg) - 1):
            tokens.append(seg[idx : idx + 2])
    return tokens


def _encode_dense_vector(text: str) -> tuple[float, ...]:
    """Build deterministic L2-normalized vector combining concept clusters and hashed n-grams."""
    norm = unicodedata.normalize("NFKC", text).lower()
    concept_dim = len(SWITCHING_CONCEPT_CLUSTERS)
    vec = [0.0] * (concept_dim + HASH_VECTOR_DIM)
    for idx, (_, terms) in enumerate(SWITCHING_CONCEPT_CLUSTERS):
        hits = sum(1 for term in terms if term in norm)
        if hits > 0:
            vec[idx] = 1.0 + math.log1p(hits)

    for tok in _tokenize_for_index(norm):
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=4).digest()
        bucket = int.from_bytes(digest, "big") % HASH_VECTOR_DIM
        sign = 1.0 if (digest[0] & 1) == 0 else -1.0
        vec[concept_dim + bucket] += 0.35 * sign

    norm_sq = sum(v * v for v in vec)
    if not math.isfinite(norm_sq) or norm_sq <= 1e-12:
        return tuple(0.0 for _ in vec)
    inv_norm = 1.0 / math.sqrt(norm_sq)
    return tuple(v * inv_norm for v in vec)


def _cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    if len(vec_a) != len(vec_b) or not vec_a:
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    if not math.isfinite(dot):
        return 0.0
    return max(0.0, min(1.0, dot))


def fuse_scores_rrf(
    item_keys: Sequence[tuple[str, str]],
    lexical_scores: Mapping[tuple[str, str], float],
    vector_scores: Mapping[tuple[str, str], float],
    rrf_k: int = 40,
    lexical_weight: float = 0.55,
    semantic_weight: float = 0.45,
) -> dict[tuple[str, str], tuple[int, int, float]]:
    """Fuse two heterogeneous score channels via scale-invariant Reciprocal Rank Fusion."""
    if not item_keys:
        return {}
    k_val = max(1, int(rrf_k))
    w_lex = max(0.0, sanitize_finite_score(lexical_weight, fallback=0.5))
    w_sem = max(0.0, sanitize_finite_score(semantic_weight, fallback=0.5))
    w_total = w_lex + w_sem
    if w_total <= 1e-12:
        w_lex, w_sem = 0.5, 0.5
    else:
        w_lex, w_sem = w_lex / w_total, w_sem / w_total

    lex_order = sorted(
        item_keys,
        key=lambda key: (-sanitize_finite_score(lexical_scores.get(key, 0.0)), key[0], key[1]),
    )
    vec_order = sorted(
        item_keys,
        key=lambda key: (-sanitize_finite_score(vector_scores.get(key, 0.0)), key[0], key[1]),
    )
    lex_rank = {key: rank for rank, key in enumerate(lex_order, start=1)}
    vec_rank = {key: rank for rank, key in enumerate(vec_order, start=1)}

    fused: dict[tuple[str, str], tuple[int, int, float]] = {}
    for key in item_keys:
        lr = lex_rank[key]
        vr = vec_rank[key]
        score = (w_lex / (k_val + lr)) + (w_sem / (k_val + vr))
        fused[key] = (lr, vr, sanitize_finite_score(score, fallback=0.0))
    return fused


class HybridSubstationRanker:
    """BM25 + dense switching-term cosine + RRF retriever scoped strictly to authorized clauses."""

    def __init__(
        self,
        bm25_k1: float = 1.4,
        bm25_b: float = 0.72,
        rrf_k: int = 40,
        lexical_weight: float = 0.55,
        semantic_weight: float = 0.45,
        top_k: int = 5,
        min_fused_score: float = 0.005,
        temperature: float = 1.0,
        voltage_mismatch_policy: str = "block",
        voltage_mismatch_lexical_penalty: float = 0.15,
        voltage_mismatch_semantic_penalty: float = 0.30,
        cross_station_lexical_penalty: float = 0.15,
        cross_station_semantic_penalty: float = 0.25,
        context_rerank: bool = True,
    ) -> None:
        self.bm25_k1 = max(0.1, float(bm25_k1))
        self.bm25_b = max(0.0, min(1.0, float(bm25_b)))
        self.rrf_k = max(1, int(rrf_k))
        self.lexical_weight = float(lexical_weight)
        self.semantic_weight = float(semantic_weight)
        self.top_k = max(1, int(top_k))
        self.min_fused_score = max(0.0, float(min_fused_score))
        self.temperature = max(1e-4, float(temperature))
        policy = str(voltage_mismatch_policy or "block").strip().lower()
        self.voltage_mismatch_policy = policy if policy in {"block", "downrank", "off"} else "block"
        self.voltage_mismatch_lexical_penalty = max(0.0, min(1.0, float(voltage_mismatch_lexical_penalty)))
        self.voltage_mismatch_semantic_penalty = max(0.0, min(1.0, float(voltage_mismatch_semantic_penalty)))
        self.cross_station_lexical_penalty = max(0.0, min(1.0, float(cross_station_lexical_penalty)))
        self.cross_station_semantic_penalty = max(0.0, min(1.0, float(cross_station_semantic_penalty)))
        self.context_rerank = bool(context_rerank)

    def _revision_searchable_text(self, rev: ProtocolRevision) -> str:
        voltage_segment = f"{int(rev.voltage_kv)}kV" if int(rev.voltage_kv or 0) > 0 else ""
        tags = " ".join(rev.equipment_tags)
        return f"{rev.substation} {voltage_segment} {rev.title} {tags} {rev.raw_text}".replace("  ", " ")

    def rank_authorized(
        self,
        query: ResolvedDispatchQuery,
        pruned: PrunedCorpusResult,
        top_k: int | None = None,
    ) -> RetrievalResult:
        """Retrieve and fuse top-k clauses exclusively from M2's authorized corpus."""
        clearance_key = pruned.principal.clearance_key()
        if pruned.is_authorized_empty:
            return RetrievalResult(
                status="AUTHORIZED_SET_EMPTY",
                edition=pruned.edition,
                config_hash=pruned.config_hash,
                clearance_key=clearance_key,
                authorized_pool_size=0,
                cache_hit=False,
                hits=(),
                diagnostics={"reason": "No clauses passed regional ACL clearance; fallback disabled."},
            )

        if query.is_empty_intent or not query.rewritten_query.strip():
            return RetrievalResult(
                status="EMPTY_QUERY_INTENT",
                edition=pruned.edition,
                config_hash=pruned.config_hash,
                clearance_key=clearance_key,
                authorized_pool_size=len(pruned.authorized_revisions),
                cache_hit=False,
                hits=(),
                diagnostics={"reason": "Query contains no meaningful dispatch switching terms."},
            )

        revs = pruned.authorized_revisions
        n_docs = len(revs)
        station_context = build_station_context(query, revs)
        query_tokens = list(query.switching_tokens) or _tokenize_for_index(query.rewritten_query)
        query_token_set = set(query_tokens)
        query_vec = _encode_dense_vector(query.rewritten_query)

        doc_tokens_map: dict[tuple[str, str], list[str]] = {}
        doc_tf_map: dict[tuple[str, str], Counter[str]] = {}
        df_counter: Counter[str] = Counter()
        total_len = 0

        for rev in revs:
            key = (rev.clause_id, rev.revision_id)
            toks = _tokenize_for_index(self._revision_searchable_text(rev))
            doc_tokens_map[key] = toks
            tf = Counter(toks)
            doc_tf_map[key] = tf
            total_len += len(toks)
            for term in tf:
                df_counter[term] += 1

        avgdl = max(1.0, total_len / float(n_docs))
        bm25_scores: dict[tuple[str, str], float] = {}
        vector_scores: dict[tuple[str, str], float] = {}
        matched_terms_map: dict[tuple[str, str], tuple[str, ...]] = {}
        rev_by_key: dict[tuple[str, str], ProtocolRevision] = {}
        context_class_by_key: dict[tuple[str, str], str] = {}

        for rev in revs:
            key = (rev.clause_id, rev.revision_id)
            rev_by_key[key] = rev
            tf = doc_tf_map[key]
            dl = float(len(doc_tokens_map[key]))
            bm25 = 0.0
            matched: list[str] = []
            for q_tok in query_token_set:
                freq = tf.get(q_tok, 0)
                if freq <= 0:
                    continue
                matched.append(q_tok)
                df = df_counter.get(q_tok, 0)
                idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
                denom = freq + self.bm25_k1 * (1.0 - self.bm25_b + self.bm25_b * (dl / avgdl))
                bm25 += idf * ((freq * (self.bm25_k1 + 1.0)) / max(1e-9, denom))

            # Station/voltage context policy. Umbrella clauses (no concrete station)
            # are never penalized for the missing station name; cross-station specific
            # clauses keep strong suppression; same-station voltage contradictions are
            # suppressed per the configured guard policy.
            context_class = station_context.classify(rev)
            context_class_by_key[key] = context_class
            voltage_guard_active = self.voltage_mismatch_policy != "off"
            if context_class == CONTEXT_OTHER_STATION:
                bm25 *= self.cross_station_lexical_penalty
            elif context_class == CONTEXT_VOLTAGE_MISMATCH and voltage_guard_active:
                bm25 *= self.voltage_mismatch_lexical_penalty

            doc_vec = _encode_dense_vector(self._revision_searchable_text(rev))
            vec_sim = _cosine_similarity(query_vec, doc_vec)
            if context_class == CONTEXT_OTHER_STATION:
                vec_sim *= self.cross_station_semantic_penalty
            elif context_class == CONTEXT_VOLTAGE_MISMATCH and voltage_guard_active:
                vec_sim *= self.voltage_mismatch_semantic_penalty

            bm25_scores[key] = sanitize_finite_score(bm25, fallback=0.0)
            vector_scores[key] = sanitize_finite_score(vec_sim, fallback=0.0)
            matched_terms_map[key] = tuple(sorted(matched))

        # Keep only candidates with genuine lexical or semantic signal.
        relevant_keys = [
            key
            for key in rev_by_key
            if bm25_scores[key] > 0.35 or vector_scores[key] >= 0.35
        ]
        if not relevant_keys:
            return RetrievalResult(
                status="NO_RELEVANT_AUTHORIZED_MATCH",
                edition=pruned.edition,
                config_hash=pruned.config_hash,
                clearance_key=clearance_key,
                authorized_pool_size=n_docs,
                cache_hit=False,
                hits=(),
                diagnostics={
                    "reason": "No authorized clause met minimum lexical or semantic relevance.",
                    "station_context": station_context.to_diagnostics(),
                    "context_class_counts": dict(Counter(context_class_by_key[k] for k in rev_by_key)),
                },
            )

        fused_map = fuse_scores_rrf(
            item_keys=relevant_keys,
            lexical_scores=bm25_scores,
            vector_scores=vector_scores,
            rrf_k=self.rrf_k,
            lexical_weight=self.lexical_weight,
            semantic_weight=self.semantic_weight,
        )

        def _order_key(key: tuple[str, str]) -> tuple[int, float, str, str]:
            fused_score = fused_map[key][2]
            if self.context_rerank and self.voltage_mismatch_policy != "off":
                tier = CONTEXT_TIER.get(context_class_by_key[key], 0)
            else:
                tier = 0
            return (tier, -fused_score, key[0], key[1])

        ordered_keys = sorted(relevant_keys, key=_order_key)
        limit = max(1, int(top_k)) if top_k is not None else self.top_k

        # Policy "block": remove clear same-station voltage contradictions from the
        # answerable hit list while preserving them as auditable suppressed hits.
        blocked_keys: list[tuple[str, str]] = []
        eligible_ordered: list[tuple[str, str]] = []
        for key in ordered_keys:
            if (
                self.voltage_mismatch_policy == "block"
                and context_class_by_key[key] == CONTEXT_VOLTAGE_MISMATCH
            ):
                blocked_keys.append(key)
            else:
                eligible_ordered.append(key)

        selected_keys = [
            key for key in eligible_ordered[:limit] if fused_map[key][2] >= self.min_fused_score
        ]

        def _make_hit(key: tuple[str, str], calibrated_weight: float) -> RetrievedClauseHit:
            context_class = context_class_by_key[key]
            return RetrievedClauseHit(
                revision=rev_by_key[key],
                bm25_score=bm25_scores[key],
                vector_score=vector_scores[key],
                lexical_rank=fused_map[key][0],
                vector_rank=fused_map[key][1],
                rrf_score=fused_map[key][2],
                calibrated_weight=calibrated_weight,
                matched_terms=matched_terms_map[key],
                context_status=context_class,
                context_tier=CONTEXT_TIER.get(context_class, 0),
            )

        suppressed_hits = tuple(_make_hit(key, 0.0) for key in blocked_keys)
        guard_records = [
            {
                "clause_id": key[0],
                "revision_id": key[1],
                "substation": rev_by_key[key].substation,
                "clause_voltage_kv": int(rev_by_key[key].voltage_kv or 0),
                "query_voltage_kv": station_context.voltage_for_station(rev_by_key[key].substation),
                "context_status": context_class_by_key[key],
                "rrf_score": round(fused_map[key][2], 6),
                "action": "blocked",
            }
            for key in blocked_keys
        ]

        if not selected_keys:
            return RetrievalResult(
                status="NO_RELEVANT_AUTHORIZED_MATCH",
                edition=pruned.edition,
                config_hash=pruned.config_hash,
                clearance_key=clearance_key,
                authorized_pool_size=n_docs,
                cache_hit=False,
                hits=(),
                suppressed_hits=suppressed_hits,
                diagnostics={
                    "reason": "All candidates fell below min_fused_score threshold or were voltage-guarded.",
                    "relevant_candidates": len(relevant_keys),
                    "station_context": station_context.to_diagnostics(),
                    "context_class_counts": dict(Counter(context_class_by_key[k] for k in relevant_keys)),
                    "voltage_guard": {
                        "policy": self.voltage_mismatch_policy,
                        "blocked_count": len(blocked_keys),
                        "blocked": guard_records,
                    },
                },
            )

        selected_rrf = [fused_map[key][2] for key in selected_keys]
        weights = stable_softmax_weights(selected_rrf, temperature=self.temperature)
        hits = tuple(_make_hit(key, weights[idx]) for idx, key in enumerate(selected_keys))

        downranked_mismatches = [
            hit.to_dict()
            for hit in hits
            if hit.context_status == CONTEXT_VOLTAGE_MISMATCH
        ]
        return RetrievalResult(
            status="OK",
            edition=pruned.edition,
            config_hash=pruned.config_hash,
            clearance_key=clearance_key,
            authorized_pool_size=n_docs,
            cache_hit=False,
            hits=hits,
            suppressed_hits=suppressed_hits,
            diagnostics={
                "relevant_candidates": len(relevant_keys),
                "rrf_k": self.rrf_k,
                "weight_sum": round(sum(weights), 6),
                "station_context": station_context.to_diagnostics(),
                "context_class_counts": dict(Counter(context_class_by_key[k] for k in relevant_keys)),
                "voltage_guard": {
                    "policy": self.voltage_mismatch_policy,
                    "blocked_count": len(blocked_keys),
                    "blocked": guard_records,
                    "downranked_count": len(downranked_mismatches),
                    "downranked": downranked_mismatches,
                },
            },
        )
