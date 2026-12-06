"""Unit tests for M2 region_clearance_gate (includes )."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from grid_rag_sentinel.core import ProtocolWalDatabase
from grid_rag_sentinel.protocol_chain_store import (
    ProtocolChainStoreService,
    RegionalAclRule,
)
from grid_rag_sentinel.region_clearance_gate import (
    ClearancePrincipal,
    RegionClearanceGateService,
)

SAMPLE_DATASET = Path(__file__).resolve().parents[1] / "sample_data" / "grid_protocols_normal.json"


class TestRegionClearanceGate(unittest.TestCase):
    """Tests for regional ACL pre-retrieval pruning and single/batch invariance."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_m2_")
        self.db = ProtocolWalDatabase(Path(self._tmp.name) / "m2.db")
        self.store = ProtocolChainStoreService(db=self.db)
        self.snapshot = self.store.seed_from_dataset(SAMPLE_DATASET)
        self.gate = RegionClearanceGateService()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_pre_filter_and_batch_single_invariance(self) -> None:
        """Batch pruning across mixed regions/tiers matches single pruning bit-for-bit."""
        principals = [
            ClearancePrincipal("OP-SZ-1", "CN-EC-JS-SZ", "PREFECTURAL"),
            ClearancePrincipal("OP-JS-1", "CN-EC-JS", "PROVINCIAL"),
            ClearancePrincipal("OP-ZJ-1", "CN-EC-ZJ", "PROVINCIAL"),
            ClearancePrincipal("OP-EC-1", "CN-EC", "REGIONAL"),
            ClearancePrincipal("OP-NC-1", "CN-NC", "REGIONAL"),
            ClearancePrincipal("OP-NAT-1", "CN", "NATIONAL"),
        ]
        self.assertTrue(self.gate.verify_single_batch_invariance(principals, self.snapshot))

        batched = self.gate.prune_batch(principals, self.snapshot)
        reversed_batch = self.gate.prune_batch(list(reversed(principals)), self.snapshot)
        for idx, res in enumerate(batched):
            mirror = reversed_batch[len(principals) - 1 - idx]
            self.assertEqual(res.authorized_keys(), mirror.authorized_keys())
            self.assertEqual(res.edition, self.snapshot.edition)
            self.assertEqual(res.config_hash, self.snapshot.config_hash)

    def test_prefectural_dispatcher_cannot_access_provincial_or_national_clauses(self) -> None:
        """Suzhou prefectural dispatcher sees only CN-EC-JS-SZ PREFECTURAL clauses."""
        principal = ClearancePrincipal("OP-SZ-019", "CN-EC-JS-SZ", "PREFECTURAL")
        pruned = self.gate.prune_for_dispatcher(principal, self.snapshot)
        auth_ids = {rev.clause_id for rev in pruned.authorized_revisions}
        self.assertEqual(auth_ids, {"GD-EC-JS-SZ-220-01"})
        self.assertNotIn("GD-EC-JS-500-01", auth_ids)
        self.assertNotIn("GD-NAT-BLACKSTART-01", auth_ids)
        self.assertNotIn("GD-EC-ZJ-500-01", auth_ids)

    def test_provincial_dispatcher_inherits_subordinate_but_blocks_sibling_province(self) -> None:
        """Jiangsu provincial dispatcher sees CN-EC-JS and CN-EC-JS-SZ, never Zhejiang or North China."""
        principal = ClearancePrincipal("OP-JS-042", "CN-EC-JS", "PROVINCIAL")
        pruned = self.gate.prune_for_dispatcher(principal, self.snapshot)
        auth_regions = {rev.region_code for rev in pruned.authorized_revisions}
        self.assertEqual(auth_regions, {"CN-EC-JS", "CN-EC-JS-SZ"})
        self.assertFalse(
            self.gate.is_clause_authorized(principal, "GD-EC-ZJ-500-01", "REV-2026-01", self.snapshot)
        )
        self.assertFalse(
            self.gate.is_clause_authorized(principal, "GD-NC-500-01", "REV-2026-01", self.snapshot)
        )
        self.assertFalse(
            self.gate.is_clause_authorized(principal, "GD-EC-500-TIE-01", "REV-2026-01", self.snapshot)
        )

    def test_regional_dispatcher_sees_east_china_hierarchy_but_not_north_china_or_national(self) -> None:
        """East China regional dispatcher accesses CN-EC subtree but is blocked from CN-NC and CN."""
        principal = ClearancePrincipal("OP-EC-007", "CN-EC", "REGIONAL")
        pruned = self.gate.prune_for_dispatcher(principal, self.snapshot)
        auth_ids = {rev.clause_id for rev in pruned.authorized_revisions}
        self.assertIn("GD-EC-500-TIE-01", auth_ids)
        self.assertIn("GD-EC-JS-500-01", auth_ids)
        self.assertIn("GD-EC-ZJ-500-01", auth_ids)
        self.assertNotIn("GD-NC-500-01", auth_ids)
        self.assertNotIn("GD-NAT-BLACKSTART-01", auth_ids)

    def test_national_dispatcher_can_inspect_all_tiers_and_regions(self) -> None:
        """National dispatch center (CN / NATIONAL) supervises all grid tiers."""
        principal = ClearancePrincipal("OP-NAT-001", "CN", "NATIONAL")
        pruned = self.gate.prune_for_dispatcher(principal, self.snapshot)
        self.assertEqual(len(pruned.authorized_revisions), len(self.snapshot.revisions))
        self.assertEqual(len(pruned.blocked_revisions), 0)

    def test_unknown_region_or_invalid_tier_yields_empty_authorized_set(self) -> None:
        """Malformed tier or unknown region fails closed with zero authorized revisions."""
        bad_tier = self.gate.prune_for_dispatcher(
            ClearancePrincipal("OP-BAD-1", "CN-EC-JS", "SUPERUSER"), self.snapshot
        )
        self.assertTrue(bad_tier.is_authorized_empty)
        reasons = self.gate.summarize_blocked_by_reason(bad_tier)
        self.assertEqual(reasons.get("INVALID_DISPATCHER_TIER"), len(self.snapshot.revisions))

        unknown_region = self.gate.prune_for_dispatcher(
            ClearancePrincipal("OP-NW-1", "CN-NW-XJ", "PROVINCIAL"), self.snapshot
        )
        self.assertTrue(unknown_region.is_authorized_empty)

    def test_dynamic_acl_rule_tightening_immediately_blocks_previously_visible_region(self) -> None:
        """Updating an ACL rule in WAL to explicitly deny CN-EC propagates to M2 pruning."""
        principal = ClearancePrincipal("OP-EC-007", "CN-EC", "REGIONAL")
        self.assertTrue(
            self.gate.is_clause_authorized(principal, "GD-EC-JS-500-01", "REV-2026-02", self.snapshot)
        )
        tightened_rule = RegionalAclRule(
            rule_id="ACL-EC-JS-01",
            region_code="CN-EC-JS",
            min_tier="PROVINCIAL",
            allowed_prefixes=("CN-EC-JS",),
            denied_regions=("CN-EC-ZJ", "CN-NC", "CN-EC"),
            restricted_tags=("220kv_bus_transfer",),
            version=1,
        )
        self.store.commit_acl_rule(tightened_rule, expected_version=1)
        new_snap = self.store.get_snapshot()
        self.assertFalse(
            self.gate.is_clause_authorized(principal, "GD-EC-JS-500-01", "REV-2026-02", new_snap)
        )


if __name__ == "__main__":
    unittest.main()
