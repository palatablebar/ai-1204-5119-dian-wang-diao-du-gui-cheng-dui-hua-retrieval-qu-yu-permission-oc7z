"""Public contracts for M2 region_clearance_gate."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from grid_rag_sentinel.protocol_chain_store.contracts import ProtocolRevision


@dataclass(frozen=True)
class ClearancePrincipal:
    """Identity and regional dispatch clearance of a querying dispatcher."""

    dispatcher_id: str
    region_code: str
    clearance_tier: str

    def normalized(self) -> "ClearancePrincipal":
        return ClearancePrincipal(
            dispatcher_id=str(self.dispatcher_id).strip() or "UNKNOWN",
            region_code=str(self.region_code).strip().upper(),
            clearance_tier=str(self.clearance_tier).strip().upper(),
        )

    def clearance_key(self) -> str:
        norm = self.normalized()
        return f"{norm.region_code}|{norm.clearance_tier}"

    def to_dict(self) -> dict[str, Any]:
        norm = self.normalized()
        return {
            "dispatcher_id": norm.dispatcher_id,
            "region_code": norm.region_code,
            "clearance_tier": norm.clearance_tier,
        }


@dataclass(frozen=True)
class ClearanceBlockReason:
    """Audit record explaining why a protocol revision was pruned before retrieval."""

    clause_id: str
    revision_id: str
    clause_region: str
    clause_tier: str
    reason_code: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "revision_id": self.revision_id,
            "clause_region": self.clause_region,
            "clause_tier": self.clause_tier,
            "reason_code": self.reason_code,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class PrunedCorpusResult:
    """Output of M2 pre-retrieval ACL pruning for a single dispatcher."""

    principal: ClearancePrincipal
    edition: int
    config_hash: str
    authorized_revisions: tuple[ProtocolRevision, ...]
    blocked_revisions: tuple[ClearanceBlockReason, ...]
    total_inspected: int

    @property
    def is_authorized_empty(self) -> bool:
        return len(self.authorized_revisions) == 0

    def authorized_keys(self) -> tuple[tuple[str, str], ...]:
        return tuple((rev.clause_id, rev.revision_id) for rev in self.authorized_revisions)

    def to_dict(self) -> dict[str, Any]:
        return {
            "principal": self.principal.to_dict(),
            "edition": self.edition,
            "config_hash": self.config_hash,
            "total_inspected": self.total_inspected,
            "authorized_count": len(self.authorized_revisions),
            "blocked_count": len(self.blocked_revisions),
            "authorized_keys": [f"{c}/{r}" for c, r in self.authorized_keys()],
            "blocked_revisions": [item.to_dict() for item in self.blocked_revisions],
        }
