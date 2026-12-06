"""Public contracts for M7 grid_compliance_log."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ComplianceBreachDetail:
    """Single compliance invariant failure detected during audit verification."""

    check_name: str
    clause_id: str
    revision_id: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_name": self.check_name,
            "clause_id": self.clause_id,
            "revision_id": self.revision_id,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ComplianceAuditRecord:
    """Persisted audit ledger row for a single grid dispatch protocol inquiry."""

    audit_id: str
    session_id: str
    dispatcher_id: str
    dispatcher_region: str
    dispatcher_tier: str
    edition: int
    config_hash: str
    operation_at: str
    decision_status: str
    refusal_reason: str | None
    cited_clause_ids: tuple[str, ...]
    dropped_revoked_count: int
    unauthorized_blocked_count: int
    zero_breach_verified: bool
    breaches: tuple[ComplianceBreachDetail, ...]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "session_id": self.session_id,
            "dispatcher_id": self.dispatcher_id,
            "dispatcher_region": self.dispatcher_region,
            "dispatcher_tier": self.dispatcher_tier,
            "edition": self.edition,
            "config_hash": self.config_hash,
            "operation_at": self.operation_at,
            "decision_status": self.decision_status,
            "refusal_reason": self.refusal_reason,
            "cited_clause_ids": list(self.cited_clause_ids),
            "dropped_revoked_count": self.dropped_revoked_count,
            "unauthorized_blocked_count": self.unauthorized_blocked_count,
            "zero_breach_verified": self.zero_breach_verified,
            "breaches": [b.to_dict() for b in self.breaches],
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class CompliancePipelineRequest:
    """End-to-end compliance query request spanning M1 through M7."""

    session_id: str
    dispatcher_id: str
    dispatcher_region: str
    dispatcher_tier: str
    operation_at: str
    turns: tuple[str, ...]
    top_k: int = 5

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "CompliancePipelineRequest":
        raw_turns = payload.get("turns", [])
        if isinstance(raw_turns, str):
            turns = (raw_turns,)
        else:
            turns = tuple(str(t) for t in raw_turns)
        return cls(
            session_id=str(payload.get("session_id") or "DISP-SESSION"),
            dispatcher_id=str(payload.get("dispatcher_id") or "OP-UNKNOWN"),
            dispatcher_region=str(payload.get("dispatcher_region") or "").strip().upper(),
            dispatcher_tier=str(payload.get("dispatcher_tier") or "").strip().upper(),
            operation_at=str(payload.get("operation_at") or "").strip(),
            turns=turns,
            top_k=max(1, int(payload.get("top_k", 5))),
        )


@dataclass(frozen=True)
class ComplianceVerificationReport:
    """Complete compliance verification bundle returned to callers and exported to JSON."""

    audit_record: ComplianceAuditRecord
    parsed_query: dict[str, Any]
    clearance_summary: dict[str, Any]
    retrieval_summary: dict[str, Any]
    lifecycle_summary: dict[str, Any]
    grounded_answer: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_record": self.audit_record.to_dict(),
            "parsed_query": self.parsed_query,
            "clearance_summary": self.clearance_summary,
            "retrieval_summary": self.retrieval_summary,
            "lifecycle_summary": self.lifecycle_summary,
            "grounded_answer": self.grounded_answer,
        }
