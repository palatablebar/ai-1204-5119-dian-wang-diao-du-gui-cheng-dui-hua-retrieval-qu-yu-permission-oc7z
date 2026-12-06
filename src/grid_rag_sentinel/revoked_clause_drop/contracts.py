"""Public contracts for M5 revoked_clause_drop."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from grid_rag_sentinel.protocol_chain_store.contracts import ProtocolRevision


@dataclass(frozen=True)
class DroppedClauseRecord:
    """Record describing a retrieved clause blocked at operation_at due to lifecycle state."""

    clause_id: str
    revision_id: str
    protocol_code: str
    clause_family_id: str
    drop_reason: str
    effective_from: str
    effective_to: str | None
    revoked_at: str | None
    superseded_by: str | None
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "revision_id": self.revision_id,
            "protocol_code": self.protocol_code,
            "clause_family_id": self.clause_family_id,
            "drop_reason": self.drop_reason,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "revoked_at": self.revoked_at,
            "superseded_by": self.superseded_by,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ValidClauseCandidate:
    """Active, non-revoked protocol clause verified effective at operation_at."""

    revision: ProtocolRevision
    rrf_score: float
    bm25_score: float
    vector_score: float
    normalized_weight: float
    matched_terms: tuple[str, ...]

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
            "effective_from": self.revision.effective_from,
            "effective_to": self.revision.effective_to,
            "rrf_score": round(self.rrf_score, 6),
            "bm25_score": round(self.bm25_score, 6),
            "vector_score": round(self.vector_score, 6),
            "normalized_weight": round(self.normalized_weight, 6),
            "matched_terms": list(self.matched_terms),
        }


@dataclass(frozen=True)
class LifecycleFilterResult:
    """Output of M5 temporal validity & revocation enforcement."""

    status: str
    operation_at: str
    edition: int
    config_hash: str
    valid_candidates: tuple[ValidClauseCandidate, ...]
    dropped_clauses: tuple[DroppedClauseRecord, ...]
    blocked_obsolete_alerts: tuple[str, ...]

    @property
    def has_valid_candidates(self) -> bool:
        return len(self.valid_candidates) > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "operation_at": self.operation_at,
            "edition": self.edition,
            "config_hash": self.config_hash,
            "valid_count": len(self.valid_candidates),
            "dropped_count": len(self.dropped_clauses),
            "valid_candidates": [cand.to_dict() for cand in self.valid_candidates],
            "dropped_clauses": [rec.to_dict() for rec in self.dropped_clauses],
            "blocked_obsolete_alerts": list(self.blocked_obsolete_alerts),
        }
