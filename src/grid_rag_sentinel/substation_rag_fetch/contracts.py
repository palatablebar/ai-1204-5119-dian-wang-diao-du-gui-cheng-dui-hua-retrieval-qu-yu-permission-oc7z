"""Public contracts for M4 substation_rag_fetch."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from grid_rag_sentinel.protocol_chain_store.contracts import ProtocolRevision


@dataclass(frozen=True)
class RetrievedClauseHit:
    """Single ranked protocol clause returned by hybrid BM25 + vector RRF retrieval."""

    revision: ProtocolRevision
    bm25_score: float
    vector_score: float
    lexical_rank: int
    vector_rank: int
    rrf_score: float
    calibrated_weight: float
    matched_terms: tuple[str, ...]
    context_status: str = "STATION_VOLTAGE_MATCH"
    context_tier: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.revision.clause_id,
            "revision_id": self.revision.revision_id,
            "protocol_code": self.revision.protocol_code,
            "title": self.revision.title,
            "region_code": self.revision.region_code,
            "clearance_tier": self.revision.clearance_tier,
            "substation": self.revision.substation,
            "voltage_kv": self.revision.voltage_kv,
            "status": self.revision.status,
            "bm25_score": round(self.bm25_score, 6),
            "vector_score": round(self.vector_score, 6),
            "lexical_rank": self.lexical_rank,
            "vector_rank": self.vector_rank,
            "rrf_score": round(self.rrf_score, 6),
            "calibrated_weight": round(self.calibrated_weight, 6),
            "matched_terms": list(self.matched_terms),
            "context_status": self.context_status,
            "context_tier": self.context_tier,
        }


@dataclass(frozen=True)
class RetrievalCacheStats:
    """Telemetry counters for edition/config_hash-keyed retrieval cache."""

    active_edition: int
    active_config_hash: str
    cache_entries: int
    cache_hits: int
    cache_misses: int
    cache_invalidations: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_edition": self.active_edition,
            "active_config_hash": self.active_config_hash,
            "cache_entries": self.cache_entries,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "cache_invalidations": self.cache_invalidations,
        }


@dataclass(frozen=True)
class RetrievalResult:
    """Complete retrieval outcome bound to the exact ACL-pruned corpus and WAL edition."""

    status: str
    edition: int
    config_hash: str
    clearance_key: str
    authorized_pool_size: int
    cache_hit: bool
    hits: tuple[RetrievedClauseHit, ...]
    diagnostics: dict[str, Any]
    # Candidates removed from ``hits`` by the station/voltage guard (e.g. same-station
    # voltage contradiction under policy="block"). Retained for audit/observability.
    suppressed_hits: tuple[RetrievedClauseHit, ...] = ()

    @property
    def has_hits(self) -> bool:
        return len(self.hits) > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "edition": self.edition,
            "config_hash": self.config_hash,
            "clearance_key": self.clearance_key,
            "authorized_pool_size": self.authorized_pool_size,
            "cache_hit": self.cache_hit,
            "hit_count": len(self.hits),
            "hits": [hit.to_dict() for hit in self.hits],
            "suppressed_hit_count": len(self.suppressed_hits),
            "suppressed_hits": [hit.to_dict() for hit in self.suppressed_hits],
            "diagnostics": dict(self.diagnostics),
        }
