"""Public service facade for M5 revoked_clause_drop."""

from __future__ import annotations

from grid_rag_sentinel.protocol_chain_store.contracts import (
    EditionSnapshot,
    ProtocolRevision,
    parse_iso_timestamp,
)
from grid_rag_sentinel.substation_rag_fetch.contracts import RetrievalResult

from .contracts import LifecycleFilterResult
from .lifecycle_guard import ClauseLifecycleGuard


class RevokedClauseDropService:
    """Facade enforcing operation-timestamp clause validity and obsolete switching interception."""

    def __init__(self) -> None:
        self._guard = ClauseLifecycleGuard()

    def filter_at_operation_time(
        self,
        retrieval: RetrievalResult,
        operation_at: str,
        snapshot: EditionSnapshot | None = None,
    ) -> LifecycleFilterResult:
        """Strip revoked, superseded, expired, and not-yet-effective hits at operation_at."""
        return self._guard.filter_retrieval(
            retrieval=retrieval,
            operation_at=operation_at,
            snapshot=snapshot,
        )

    def is_revision_effective_at(self, revision: ProtocolRevision, operation_at: str) -> bool:
        """Check whether a single protocol revision is legally active at operation_at."""
        try:
            op_dt = parse_iso_timestamp(operation_at)
        except ValueError:
            return False
        if op_dt is None or revision.status != "ACTIVE":
            return False
        if revision.revoked_at is not None:
            rev_dt = parse_iso_timestamp(revision.revoked_at)
            if rev_dt is not None and rev_dt <= op_dt:
                return False
        start_dt = parse_iso_timestamp(revision.effective_from)
        if start_dt is None or op_dt < start_dt:
            return False
        end_dt = parse_iso_timestamp(revision.effective_to)
        if end_dt is not None and op_dt >= end_dt:
            return False
        return True

    def count_drops_by_reason(self, result: LifecycleFilterResult) -> dict[str, int]:
        """Summarize dropped clause counts grouped by lifecycle drop_reason."""
        counts: dict[str, int] = {}
        for item in result.dropped_clauses:
            counts[item.drop_reason] = counts.get(item.drop_reason, 0) + 1
        return counts
