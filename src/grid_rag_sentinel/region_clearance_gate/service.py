"""Public service facade for M2 region_clearance_gate."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from grid_rag_sentinel.protocol_chain_store.contracts import (
    EditionSnapshot,
    ProtocolRevision,
)

from .acl_pruner import RegionalAclPruner
from .contracts import (
    ClearancePrincipal,
    PrunedCorpusResult,
)


class RegionClearanceGateService:
    """Facade exposing pre-retrieval regional ACL pruning and invariance verification."""

    def __init__(self, clearance_config: Mapping[str, Any] | None = None) -> None:
        cfg = clearance_config or {}
        self._pruner = RegionalAclPruner(
            tier_rank=cfg.get("tier_rank"),
            strict_region_isolation=bool(cfg.get("strict_region_isolation", True)),
            allow_downward_inheritance=bool(cfg.get("allow_downward_inheritance", True)),
        )

    def prune_for_dispatcher(
        self,
        principal: ClearancePrincipal,
        snapshot: EditionSnapshot,
    ) -> PrunedCorpusResult:
        """Prune protocol revisions for a single dispatcher before retrieval indexing."""
        return self._pruner.prune_single(principal, snapshot)

    def prune_batch(
        self,
        principals: Sequence[ClearancePrincipal],
        snapshot: EditionSnapshot,
    ) -> tuple[PrunedCorpusResult, ...]:
        """Prune protocol revisions for multiple dispatchers with guaranteed single/batch invariance."""
        return self._pruner.prune_batch(principals, snapshot)

    def verify_single_batch_invariance(
        self,
        principals: Sequence[ClearancePrincipal],
        snapshot: EditionSnapshot,
    ) -> bool:
        """Verify that batch pruning produces identical authorized keys as single pruning."""
        batched = self.prune_batch(principals, snapshot)
        for idx, principal in enumerate(principals):
            single = self.prune_for_dispatcher(principal, snapshot)
            if single.authorized_keys() != batched[idx].authorized_keys():
                return False
            if len(single.blocked_revisions) != len(batched[idx].blocked_revisions):
                return False
        return True

    def is_clause_authorized(
        self,
        principal: ClearancePrincipal,
        clause_id: str,
        revision_id: str,
        snapshot: EditionSnapshot,
    ) -> bool:
        """Check whether a specific clause revision is visible to the dispatcher."""
        result = self.prune_for_dispatcher(principal, snapshot)
        return any(
            rev.clause_id == clause_id and rev.revision_id == revision_id
            for rev in result.authorized_revisions
        )

    def summarize_blocked_by_reason(self, result: PrunedCorpusResult) -> dict[str, int]:
        """Aggregate blocked clause counts by reason_code for compliance reporting."""
        counts: dict[str, int] = {}
        for item in result.blocked_revisions:
            counts[item.reason_code] = counts.get(item.reason_code, 0) + 1
        return counts
