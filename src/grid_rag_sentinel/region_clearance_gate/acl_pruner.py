"""Regional ACL pre-filter engine guaranteeing strict isolation and batch invariance."""

from __future__ import annotations

from typing import Mapping, Sequence

from grid_rag_sentinel.protocol_chain_store.contracts import (
    EditionSnapshot,
    ProtocolRevision,
    RegionalAclRule,
)

from .contracts import (
    ClearanceBlockReason,
    ClearancePrincipal,
    PrunedCorpusResult,
)

DEFAULT_TIER_RANK: dict[str, int] = {
    "PREFECTURAL": 1,
    "PROVINCIAL": 2,
    "REGIONAL": 3,
    "NATIONAL": 4,
}


def is_region_prefix_or_equal(ancestor: str, descendant: str) -> bool:
    """Return True if ancestor equals descendant or is a dash-delimited parent prefix."""
    anc = ancestor.strip().upper()
    desc = descendant.strip().upper()
    if not anc or not desc:
        return False
    return anc == desc or desc.startswith(anc + "-")


def _find_applicable_acl_rule(
    clause_region: str, acl_rules: Sequence[RegionalAclRule]
) -> RegionalAclRule | None:
    """Select the most specific ACL rule covering clause_region by longest region prefix."""
    matches = [
        rule for rule in acl_rules if is_region_prefix_or_equal(rule.region_code, clause_region)
    ]
    if not matches:
        return None
    matches.sort(key=lambda r: (len(r.region_code), r.rule_id), reverse=True)
    return matches[0]


class RegionalAclPruner:
    """Stateless pre-retrieval clearance engine enforcing hierarchical grid ACL policies."""

    def __init__(
        self,
        tier_rank: Mapping[str, int] | None = None,
        strict_region_isolation: bool = True,
        allow_downward_inheritance: bool = True,
    ) -> None:
        self._tier_rank = dict(DEFAULT_TIER_RANK)
        if tier_rank:
            for key, val in tier_rank.items():
                self._tier_rank[str(key).strip().upper()] = int(val)
        self._strict_region_isolation = bool(strict_region_isolation)
        self._allow_downward_inheritance = bool(allow_downward_inheritance)

    def _evaluate_revision(
        self,
        principal: ClearancePrincipal,
        rev: ProtocolRevision,
        acl_rules: Sequence[RegionalAclRule],
    ) -> ClearanceBlockReason | None:
        """Return None when authorized, or a ClearanceBlockReason explaining denial."""
        norm = principal.normalized()
        dispatcher_rank = self._tier_rank.get(norm.clearance_tier)
        if dispatcher_rank is None:
            return ClearanceBlockReason(
                clause_id=rev.clause_id,
                revision_id=rev.revision_id,
                clause_region=rev.region_code,
                clause_tier=rev.clearance_tier,
                reason_code="INVALID_DISPATCHER_TIER",
                detail=f"Unrecognized dispatcher clearance tier: {norm.clearance_tier}",
            )

        if not norm.region_code:
            return ClearanceBlockReason(
                clause_id=rev.clause_id,
                revision_id=rev.revision_id,
                clause_region=rev.region_code,
                clause_tier=rev.clearance_tier,
                reason_code="MISSING_DISPATCHER_REGION",
                detail="Dispatcher region_code is empty",
            )

        clause_rank = self._tier_rank.get(rev.clearance_tier)
        if clause_rank is None:
            return ClearanceBlockReason(
                clause_id=rev.clause_id,
                revision_id=rev.revision_id,
                clause_region=rev.region_code,
                clause_tier=rev.clearance_tier,
                reason_code="INVALID_CLAUSE_TIER",
                detail=f"Unrecognized clause clearance tier: {rev.clearance_tier}",
            )

        # 1. Explicit ACL rule checks (deny-list and min_tier gate).
        rule = _find_applicable_acl_rule(rev.region_code, acl_rules)
        if rule is not None:
            for denied in rule.denied_regions:
                if is_region_prefix_or_equal(denied, norm.region_code):
                    return ClearanceBlockReason(
                        clause_id=rev.clause_id,
                        revision_id=rev.revision_id,
                        clause_region=rev.region_code,
                        clause_tier=rev.clearance_tier,
                        reason_code="DENIED_BY_EXPLICIT_ACL",
                        detail=f"Rule {rule.rule_id} denies dispatcher region {norm.region_code}",
                    )
            rule_min_rank = self._tier_rank.get(rule.min_tier, 99)
            if dispatcher_rank < rule_min_rank:
                return ClearanceBlockReason(
                    clause_id=rev.clause_id,
                    revision_id=rev.revision_id,
                    clause_region=rev.region_code,
                    clause_tier=rev.clearance_tier,
                    reason_code="INSUFFICIENT_ACL_MIN_TIER",
                    detail=f"Rule {rule.rule_id} requires {rule.min_tier}, got {norm.clearance_tier}",
                )

        # 2. Hierarchical clearance tier gate.
        if dispatcher_rank < clause_rank:
            return ClearanceBlockReason(
                clause_id=rev.clause_id,
                revision_id=rev.revision_id,
                clause_region=rev.region_code,
                clause_tier=rev.clearance_tier,
                reason_code="INSUFFICIENT_CLEARANCE_TIER",
                detail=f"Clause requires {rev.clearance_tier}, dispatcher holds {norm.clearance_tier}",
            )

        # 3. Regional jurisdiction boundary check (strict cross-region isolation).
        same_region = norm.region_code == rev.region_code
        superior_over_subordinate = self._allow_downward_inheritance and is_region_prefix_or_equal(
            norm.region_code, rev.region_code
        )
        if not (same_region or superior_over_subordinate):
            return ClearanceBlockReason(
                clause_id=rev.clause_id,
                revision_id=rev.revision_id,
                clause_region=rev.region_code,
                clause_tier=rev.clearance_tier,
                reason_code="CROSS_REGION_DENIED",
                detail=f"Dispatcher region {norm.region_code} cannot access clause region {rev.region_code}",
            )

        # 4. Explicit allowed_prefixes verification when ACL rule exists and strict isolation enabled.
        if rule is not None and self._strict_region_isolation and rule.allowed_prefixes:
            prefix_ok = any(
                is_region_prefix_or_equal(norm.region_code, prefix)
                or is_region_prefix_or_equal(prefix, norm.region_code)
                for prefix in rule.allowed_prefixes
            )
            if not prefix_ok:
                return ClearanceBlockReason(
                    clause_id=rev.clause_id,
                    revision_id=rev.revision_id,
                    clause_region=rev.region_code,
                    clause_tier=rev.clearance_tier,
                    reason_code="PREFIX_NOT_AUTHORIZED",
                    detail=f"Dispatcher region {norm.region_code} outside allowed prefixes {rule.allowed_prefixes}",
                )

        return None

    def prune_single(
        self,
        principal: ClearancePrincipal,
        snapshot: EditionSnapshot,
    ) -> PrunedCorpusResult:
        """Deterministically prune corpus before retrieval for one dispatcher."""
        norm_principal = principal.normalized()
        authorized: list[ProtocolRevision] = []
        blocked: list[ClearanceBlockReason] = []
        ordered_revisions = sorted(
            snapshot.revisions, key=lambda r: (r.clause_id, r.revision_id)
        )
        for rev in ordered_revisions:
            denial = self._evaluate_revision(norm_principal, rev, snapshot.acl_rules)
            if denial is None:
                authorized.append(rev)
            else:
                blocked.append(denial)
        return PrunedCorpusResult(
            principal=norm_principal,
            edition=snapshot.edition,
            config_hash=snapshot.config_hash,
            authorized_revisions=tuple(authorized),
            blocked_revisions=tuple(blocked),
            total_inspected=len(ordered_revisions),
        )

    def prune_batch(
        self,
        principals: Sequence[ClearancePrincipal],
        snapshot: EditionSnapshot,
    ) -> tuple[PrunedCorpusResult, ...]:
        """Evaluate a batch of dispatchers with strict per-entry isolation (single == batch[i])."""
        return tuple(self.prune_single(principal, snapshot) for principal in principals)
