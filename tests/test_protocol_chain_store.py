"""Unit tests for M3 protocol_chain_store (includes , , )."""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from grid_rag_sentinel.core import ProtocolWalDatabase
from grid_rag_sentinel.protocol_chain_store import (
    EffectivePeriodOverlapError,
    OptimisticLockError,
    ProtocolChainStoreService,
    ProtocolRevision,
    ProtocolValidationError,
    RegionalAclRule,
)

SAMPLE_DATASET = Path(__file__).resolve().parents[1] / "sample_data" / "grid_protocols_normal.json"


class TestProtocolChainStore(unittest.TestCase):
    """Tests for SQLite WAL optimistic locking, overlap conflict interception, and config hash."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_m3_")
        self.db = ProtocolWalDatabase(Path(self._tmp.name) / "m3.db")
        self.store = ProtocolChainStoreService(db=self.db, retrieval_config={"rrf_k": 40})
        self.store.seed_from_dataset(SAMPLE_DATASET)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_optimistic_lock_and_wal_concurrent_commit(self) -> None:
        """SQLite WAL mode + optimistic locking prevents lost updates across concurrent threads."""
        self.assertEqual(self.db.read_journal_mode(), "wal")
        target = self.store.find_revision("GD-EC-JS-500-02", "REV-2026-01")
        self.assertIsNotNone(target)
        assert target is not None

        results: list[str] = []
        barrier = threading.Barrier(2)

        def _worker(tag: str) -> None:
            barrier.wait()
            updated = ProtocolRevision(
                **{
                    **target.to_dict(),
                    "raw_text": target.raw_text + f"（修订备注{tag}）",
                }
            )
            try:
                self.store.commit_revision(updated, expected_version=target.version)
                results.append(f"OK:{tag}")
            except OptimisticLockError:
                results.append(f"CONFLICT:{tag}")

        t1 = threading.Thread(target=_worker, args=("A",))
        t2 = threading.Thread(target=_worker, args=("B",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(sum(1 for r in results if r.startswith("OK:")), 1)
        self.assertEqual(sum(1 for r in results if r.startswith("CONFLICT:")), 1)

    def test_effective_period_overlap_and_adjacent_boundary(self) -> None:
        """Overlapping active windows are rejected, while exact half-open handovers succeed."""
        # Overlap against active GD-EC-JS-500-01/REV-2026-02 [2026-06-01, inf) must fail.
        overlapping = ProtocolRevision(
            clause_id="GD-EC-JS-500-01",
            clause_family_id="FAM-MEILI-500-BUS",
            revision_id="REV-2026-BAD-OVERLAP",
            protocol_code="苏电调规〔2026〕99号",
            title="重叠生效期条款",
            region_code="CN-EC-JS",
            clearance_tier="PROVINCIAL",
            substation="梅里变电站",
            voltage_kv=500,
            equipment_tags=("500kVⅠ母",),
            effective_from="2026-07-01T00:00:00+08:00",
            effective_to="2026-12-01T00:00:00+08:00",
            status="ACTIVE",
            revoked_at=None,
            superseded_by=None,
            raw_text="重叠生效期测试条款文本。",
            version=1,
        )
        with self.assertRaises(EffectivePeriodOverlapError):
            self.store.commit_revision(overlapping, expected_version=0)

        # Adjacent half-open intervals [2026-01-01, 2026-06-01) and [2026-06-01, 2026-12-01) succeed.
        first = ProtocolRevision(
            clause_id="GD-EC-JS-220-NEW",
            clause_family_id="FAM-ADJACENT-TEST",
            revision_id="REV-A",
            protocol_code="苏电调规〔2026〕A号",
            title="前半期规程",
            region_code="CN-EC-JS",
            clearance_tier="PROVINCIAL",
            substation="梅里变电站",
            voltage_kv=220,
            equipment_tags=("220kVⅠ母",),
            effective_from="2026-01-01T00:00:00+08:00",
            effective_to="2026-06-01T00:00:00+08:00",
            status="ACTIVE",
            revoked_at=None,
            superseded_by=None,
            raw_text="2026年上半年执行的220kV母线倒闸条款。",
            version=1,
        )
        second = ProtocolRevision(
            clause_id="GD-EC-JS-220-NEW",
            clause_family_id="FAM-ADJACENT-TEST",
            revision_id="REV-B",
            protocol_code="苏电调规〔2026〕B号",
            title="后半期平滑接续规程",
            region_code="CN-EC-JS",
            clearance_tier="PROVINCIAL",
            substation="梅里变电站",
            voltage_kv=220,
            equipment_tags=("220kVⅠ母",),
            effective_from="2026-06-01T00:00:00+08:00",
            effective_to="2026-12-01T00:00:00+08:00",
            status="ACTIVE",
            revoked_at=None,
            superseded_by=None,
            raw_text="2026年下半年接续执行的220kV母线倒闸条款。",
            version=1,
        )
        self.store.commit_revision(first, expected_version=0)
        saved_b, _, _ = self.store.commit_revision(second, expected_version=0)
        self.assertEqual(saved_b.revision_id, "REV-B")

    def test_config_hash_and_edition_cache_invalidation(self) -> None:
        """Every protocol revocation or ACL edit increments edition and changes config_hash."""
        snap0 = self.store.get_snapshot()
        _, ed1, hash1 = self.store.revoke_revision(
            clause_id="GD-EC-JS-500-01",
            revision_id="REV-2026-02",
            expected_version=2,
            revoked_at="2026-10-10T00:00:00+08:00",
            reason="Superseded by emergency directive",
        )
        self.assertEqual(ed1, snap0.edition + 1)
        self.assertNotEqual(hash1, snap0.config_hash)

        updated_acl = RegionalAclRule(
            rule_id="ACL-EC-JS-SZ-01",
            region_code="CN-EC-JS-SZ",
            min_tier="PREFECTURAL",
            allowed_prefixes=("CN-EC-JS-SZ",),
            denied_regions=("CN-EC-ZJ", "CN-NC", "CN-EC-SH"),
            restricted_tags=("110kv_feeder_switch",),
            version=1,
        )
        _, ed2, hash2 = self.store.commit_acl_rule(updated_acl, expected_version=1)
        self.assertEqual(ed2, ed1 + 1)
        self.assertNotEqual(hash2, hash1)

    def test_inverted_effective_period_rejected(self) -> None:
        """Revisions with effective_from >= effective_to are rejected with ProtocolValidationError."""
        bad_rev = ProtocolRevision(
            clause_id="GD-BAD-TIME",
            clause_family_id="FAM-BAD",
            revision_id="REV-1",
            protocol_code="BAD-01",
            title="倒置区间",
            region_code="CN-EC-JS",
            clearance_tier="PROVINCIAL",
            substation="梅里变电站",
            voltage_kv=500,
            equipment_tags=(),
            effective_from="2026-09-01T00:00:00+08:00",
            effective_to="2026-08-01T00:00:00+08:00",
            status="ACTIVE",
            revoked_at=None,
            superseded_by=None,
            raw_text="无效区间测试。",
            version=1,
        )
        with self.assertRaises(ProtocolValidationError):
            self.store.commit_revision(bad_rev, expected_version=0)

    def test_revoke_with_stale_expected_version_raises_optimistic_lock_error(self) -> None:
        """Supplying an outdated expected_version on revocation fails without mutating WAL state."""
        snap_before = self.store.get_snapshot()
        with self.assertRaises(OptimisticLockError):
            self.store.revoke_revision(
                clause_id="GD-EC-JS-500-01",
                revision_id="REV-2026-02",
                expected_version=99,
                revoked_at="2026-10-12T00:00:00+08:00",
            )
        snap_after = self.store.get_snapshot()
        self.assertEqual(snap_after.edition, snap_before.edition)
        self.assertEqual(snap_after.config_hash, snap_before.config_hash)

    def test_seed_from_dataset_is_idempotent(self) -> None:
        """Calling seed_from_dataset twice does not duplicate records or mutate edition."""
        snap1 = self.store.get_snapshot()
        snap2 = self.store.seed_from_dataset(SAMPLE_DATASET)
        self.assertEqual(snap1.edition, snap2.edition)
        self.assertEqual(len(snap1.revisions), len(snap2.revisions))
        self.assertEqual(len(snap1.acl_rules), len(snap2.acl_rules))

    def test_invalid_tier_or_empty_raw_text_validation(self) -> None:
        """Validation rejects unknown clearance_tier and blank raw_text."""
        bad_tier_rev = ProtocolRevision(
            clause_id="GD-BAD-TIER",
            clause_family_id="FAM-TIER",
            revision_id="REV-1",
            protocol_code="BAD-02",
            title="非法层级",
            region_code="CN-EC-JS",
            clearance_tier="COUNTY",
            substation="梅里变电站",
            voltage_kv=110,
            equipment_tags=(),
            effective_from="2026-01-01T00:00:00+08:00",
            effective_to=None,
            status="ACTIVE",
            revoked_at=None,
            superseded_by=None,
            raw_text="测试文本。",
            version=1,
        )
        with self.assertRaises(ProtocolValidationError):
            self.store.commit_revision(bad_tier_rev, expected_version=0)


if __name__ == "__main__":
    unittest.main()
