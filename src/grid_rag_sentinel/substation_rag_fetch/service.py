"""Public service facade for M4 substation_rag_fetch with edition/config_hash cache invalidation."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import replace
from typing import Any, Mapping, Sequence

from grid_rag_sentinel.dispatch_turn_parser.contracts import ResolvedDispatchQuery
from grid_rag_sentinel.region_clearance_gate.contracts import PrunedCorpusResult

from .contracts import RetrievalCacheStats, RetrievalResult
from .hybrid_ranker import (
    HybridSubstationRanker,
    fuse_scores_rrf,
    safe_minmax_normalize,
    stable_softmax_weights,
)


class SubstationRagFetchService:
    """Edition-aware hybrid retrieval service with automatic config_hash cache invalidation."""

    def __init__(self, retrieval_config: Mapping[str, Any] | None = None) -> None:
        cfg = retrieval_config or {}
        self._ranker = HybridSubstationRanker(
            bm25_k1=float(cfg.get("bm25_k1", 1.4)),
            bm25_b=float(cfg.get("bm25_b", 0.72)),
            rrf_k=int(cfg.get("rrf_k", 40)),
            lexical_weight=float(cfg.get("lexical_weight", 0.55)),
            semantic_weight=float(cfg.get("semantic_weight", 0.45)),
            top_k=int(cfg.get("top_k", 5)),
            min_fused_score=float(cfg.get("min_fused_score", 0.005)),
            temperature=float(cfg.get("temperature", 1.0)),
            voltage_mismatch_policy=str(cfg.get("voltage_mismatch_policy", "block")),
            voltage_mismatch_lexical_penalty=float(cfg.get("voltage_mismatch_lexical_penalty", 0.15)),
            voltage_mismatch_semantic_penalty=float(cfg.get("voltage_mismatch_semantic_penalty", 0.30)),
            cross_station_lexical_penalty=float(cfg.get("cross_station_lexical_penalty", 0.15)),
            cross_station_semantic_penalty=float(cfg.get("cross_station_semantic_penalty", 0.25)),
            context_rerank=bool(cfg.get("context_rerank", True)),
        )
        self._cache_capacity = max(16, int(cfg.get("cache_capacity", 256)))
        self._cache: OrderedDict[tuple[Any, ...], RetrievalResult] = OrderedDict()
        self._active_edition: int = -1
        self._active_config_hash: str = ""
        self._cache_hits = 0
        self._cache_misses = 0
        self._cache_invalidations = 0

    def _sync_edition_cache(self, edition: int, config_hash: str) -> None:
        """Invalidate all cached entries whenever protocol edition or config_hash advances."""
        if self._active_edition == -1:
            self._active_edition = edition
            self._active_config_hash = config_hash
            return
        if edition != self._active_edition or config_hash != self._active_config_hash:
            if self._cache:
                self._cache.clear()
                self._cache_invalidations += 1
            self._active_edition = edition
            self._active_config_hash = config_hash

    @staticmethod
    def _context_fingerprint(query: ResolvedDispatchQuery) -> tuple[Any, ...]:
        """Stable hashable fingerprint of the switch-aware station/voltage context."""
        bindings = tuple(getattr(query, "station_voltage_bindings", ()) or ())
        if bindings:
            return tuple(
                (binding.station, binding.voltage_kv, bool(binding.active), binding.basis)
                for binding in bindings
            )
        return (tuple(query.substations), tuple(query.voltage_levels_kv))

    def retrieve(
        self,
        query: ResolvedDispatchQuery,
        pruned: PrunedCorpusResult,
        top_k: int | None = None,
    ) -> RetrievalResult:
        """Run hybrid retrieval strictly on M2-authorized clauses with edition-keyed caching."""
        self._sync_edition_cache(pruned.edition, pruned.config_hash)
        effective_top_k = max(1, int(top_k)) if top_k is not None else self._ranker.top_k
        context_fingerprint = self._context_fingerprint(query)
        cache_key = (
            pruned.edition,
            pruned.config_hash,
            pruned.principal.clearance_key(),
            query.rewritten_query,
            effective_top_k,
            context_fingerprint,
            self._ranker.voltage_mismatch_policy,
        )
        cached = self._cache.get(cache_key)
        if cached is not None:
            self._cache.move_to_end(cache_key)
            self._cache_hits += 1
            return replace(cached, cache_hit=True)

        self._cache_misses += 1
        fresh = self._ranker.rank_authorized(query=query, pruned=pruned, top_k=effective_top_k)
        self._cache[cache_key] = fresh
        if len(self._cache) > self._cache_capacity:
            self._cache.popitem(last=False)
        return fresh

    def retrieve_batch(
        self,
        queries: Sequence[ResolvedDispatchQuery],
        pruned_corpora: Sequence[PrunedCorpusResult],
        top_k: int | None = None,
    ) -> tuple[RetrievalResult, ...]:
        """Run isolated retrieval for a batch of dispatcher queries (preserves single == batch)."""
        if len(queries) != len(pruned_corpora):
            raise ValueError("queries and pruned_corpora must have equal length")
        return tuple(
            self.retrieve(query=q, pruned=p, top_k=top_k)
            for q, p in zip(queries, pruned_corpora)
        )

    def get_cache_stats(self) -> RetrievalCacheStats:
        """Return cache telemetry including invalidation count across WAL editions."""
        return RetrievalCacheStats(
            active_edition=self._active_edition,
            active_config_hash=self._active_config_hash,
            cache_entries=len(self._cache),
            cache_hits=self._cache_hits,
            cache_misses=self._cache_misses,
            cache_invalidations=self._cache_invalidations,
        )

    def compute_rrf(
        self,
        item_keys: Sequence[tuple[str, str]],
        lexical_scores: Mapping[tuple[str, str], float],
        vector_scores: Mapping[tuple[str, str], float],
    ) -> dict[tuple[str, str], tuple[int, int, float]]:
        """Expose scale-invariant RRF fusion helper for diagnostics and verification."""
        return fuse_scores_rrf(
            item_keys=item_keys,
            lexical_scores=lexical_scores,
            vector_scores=vector_scores,
            rrf_k=self._ranker.rrf_k,
            lexical_weight=self._ranker.lexical_weight,
            semantic_weight=self._ranker.semantic_weight,
        )

    def calibrate_scores(self, scores: Sequence[float], temperature: float = 1.0) -> tuple[float, ...]:
        """Expose numerically stable softmax calibration helper."""
        return stable_softmax_weights(scores, temperature=temperature)

    def normalize_scores(self, scores: Sequence[float]) -> tuple[float, ...]:
        """Expose safe min-max score normalization helper."""
        return safe_minmax_normalize(scores)
