"""Unit tests for M5 revoked_clause_drop."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from grid_rag_sentinel.core import ProtocolWalDatabase
from grid_rag_sentinel.dispatch_turn_parser import DispatchTurnParserService
from grid_rag_sentinel.protocol_chain_store import (
    ProtocolChainStoreService,
    ProtocolRevision,
)
from grid_rag_sentinel.region_clearance_gate import (
    ClearancePrincipal,
    RegionClearanceGateService,
)
from grid_rag_sentinel.revoked_clause_drop import RevokedClauseDropService
from grid_rag_sentinel.substation_rag_fetch import (
    RetrievalResult,
    RetrievedClauseHit,
    SubstationRagFetchService,
)

SAMPLE_DATASET = Path(__file__).resolve().parents[1] / "sample_data" / "grid_protocols_normal.json"


class TestRevokedClauseDrop(unittest.TestCase):
    """Tests for operation-timestamp clause validity and obsolete switching step blocking."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_m5_")
        self.db = ProtocolWalDatabase(Path(self._tmp.name) / "m5.db")
        self.store = ProtocolChainStoreService(db=self.db)
        self.snapshot = self.store.seed_from_dataset(SAMPLE_DATASET)
        self.parser = DispatchTurnParserService()
        self.gate = RegionClearanceGateService()
        self.retriever = SubstationRagFetchService()
        self.guard = RevokedClauseDropService()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_drops_revoked_2024_revision_and_keeps_active_2026_revision(self) -> None:
        """Querying Meili 500kV bus drops REV-2024-01 (REVOKED) and retains REV-2026-02 (ACTIVE)."""
        principal = ClearancePrincipal("OP-JS-042", "CN-EC-JS", "PROVINCIAL")
        query = self.parser.parse_turns(
            "M5-01",
            ["梅里500kV变电站Ⅰ母冷备用转检修合接地刀闸与电压互感器二次空开口头回报要求"],
        )
        pruned = self.gate.prune_for_dispatcher(principal, self.snapshot)
        retrieval = self.retriever.retrieve(query, pruned, top_k=5)
        filtered = self.guard.filter_at_operation_time(
            retrieval, "2026-10-15T09:30:00+08:00", snapshot=self.snapshot
        )
        valid_ids = {(c.revision.clause_id, c.revision.revision_id) for c in filtered.valid_candidates}
        dropped_ids = {(d.clause_id, d.revision_id) for d in filtered.dropped_clauses}

        self.assertIn(("GD-EC-JS-500-01", "REV-2026-02"), valid_ids)
        self.assertNotIn(("GD-EC-JS-500-01", "REV-2024-01"), valid_ids)
        self.assertIn(("GD-EC-JS-500-01", "REV-2024-01"), dropped_ids)

    def test_blocks_not_yet_effective_2027_clause_at_2026_operation_time(self) -> None:
        """Future 2027 one-key switching protocol is dropped when queried in 2026."""
        future_rev = self.store.find_revision("GD-EC-JS-500-03", "REV-2027-01")
        self.assertIsNotNone(future_rev)
        assert future_rev is not None
        self.assertFalse(self.guard.is_revision_effective_at(future_rev, "2026-10-15T09:30:00+08:00"))
        self.assertTrue(self.guard.is_revision_effective_at(future_rev, "2027-02-01T00:00:00+08:00"))

        synthetic_retrieval = RetrievalResult(
            status="OK",
            edition=self.snapshot.edition,
            config_hash=self.snapshot.config_hash,
            clearance_key="CN-EC-JS|PROVINCIAL",
            authorized_pool_size=1,
            cache_hit=False,
            hits=(
                RetrievedClauseHit(
                    revision=future_rev,
                    bm25_score=8.5,
                    vector_score=0.9,
                    lexical_rank=1,
                    vector_rank=1,
                    rrf_score=0.025,
                    calibrated_weight=1.0,
                    matched_terms=("一键顺控",),
                ),
            ),
            diagnostics={},
        )
        filtered = self.guard.filter_at_operation_time(
            synthetic_retrieval, "2026-10-15T09:30:00+08:00", snapshot=self.snapshot
        )
        self.assertEqual(filtered.status, "ALL_HITS_REVOKED_OR_INACTIVE")
        self.assertEqual(len(filtered.valid_candidates), 0)
        self.assertEqual(filtered.dropped_clauses[0].drop_reason, "NOT_YET_EFFECTIVE")

    def test_exact_half_open_expiry_boundary_drops_expired_clause(self) -> None:
        """At operation_at == effective_to, half-open [from, to) treats the revision as expired."""
        rev = ProtocolRevision(
            clause_id="GD-EXP-01",
            clause_family_id="FAM-EXP",
            revision_id="REV-EXP",
            protocol_code="苏电调规〔2026〕EXP号",
            title="到期边界测试",
            region_code="CN-EC-JS",
            clearance_tier="PROVINCIAL",
            substation="梅里变电站",
            voltage_kv=500,
            equipment_tags=("500kVⅠ母",),
            effective_from="2026-01-01T00:00:00+08:00",
            effective_to="2026-06-01T00:00:00+08:00",
            status="ACTIVE",
            revoked_at=None,
            superseded_by=None,
            raw_text="有效期截至2026年6月1日零时前。",
            version=1,
        )
        self.assertTrue(self.guard.is_revision_effective_at(rev, "2026-05-31T23:59:59+08:00"))
        self.assertFalse(self.guard.is_revision_effective_at(rev, "2026-06-01T00:00:00+08:00"))

    def test_malformed_operation_timestamp_fails_closed(self) -> None:
        """Unparseable operation_at blocks all candidate hits rather than passing them through."""
        rev = self.store.find_revision("GD-EC-JS-500-01", "REV-2026-02")
        assert rev is not None
        synthetic = RetrievalResult(
            status="OK",
            edition=self.snapshot.edition,
            config_hash=self.snapshot.config_hash,
            clearance_key="CN-EC-JS|PROVINCIAL",
            authorized_pool_size=1,
            cache_hit=False,
            hits=(
                RetrievedClauseHit(
                    revision=rev,
                    bm25_score=5.0,
                    vector_score=0.8,
                    lexical_rank=1,
                    vector_rank=1,
                    rrf_score=0.02,
                    calibrated_weight=1.0,
                    matched_terms=("接地刀闸",),
                ),
            ),
            diagnostics={},
        )
        filtered = self.guard.filter_at_operation_time(synthetic, "not-a-timestamp")
        self.assertEqual(filtered.status, "INVALID_OPERATION_TIME")
        self.assertEqual(len(filtered.valid_candidates), 0)
        self.assertEqual(len(filtered.dropped_clauses), 1)

    def test_wal_revocation_overrides_stale_hit_when_snapshot_supplied(self) -> None:
        """Supplying latest WAL snapshot drops a clause revoked after hit construction."""
        rev = self.store.find_revision("GD-EC-JS-500-01", "REV-2026-02")
        assert rev is not None
        stale_retrieval = RetrievalResult(
            status="OK",
            edition=self.snapshot.edition,
            config_hash=self.snapshot.config_hash,
            clearance_key="CN-EC-JS|PROVINCIAL",
            authorized_pool_size=1,
            cache_hit=False,
            hits=(
                RetrievedClauseHit(
                    revision=rev,
                    bm25_score=9.0,
                    vector_score=0.85,
                    lexical_rank=1,
                    vector_rank=1,
                    rrf_score=0.024,
                    calibrated_weight=1.0,
                    matched_terms=("母差保护",),
                ),
            ),
            diagnostics={},
        )
        self.store.revoke_revision(
            clause_id="GD-EC-JS-500-01",
            revision_id="REV-2026-02",
            expected_version=2,
            revoked_at="2026-10-15T08:00:00+08:00",
        )
        updated_snap = self.store.get_snapshot()
        filtered = self.guard.filter_at_operation_time(
            stale_retrieval, "2026-10-15T09:30:00+08:00", snapshot=updated_snap
        )
        self.assertEqual(filtered.status, "ALL_HITS_REVOKED_OR_INACTIVE")
        self.assertEqual(len(filtered.valid_candidates), 0)

    def test_draft_and_superseded_statuses_are_dropped_with_reason_counts(self) -> None:
        """DRAFT and SUPERSEDED clauses are dropped and summarized accurately by reason."""
        draft_rev = ProtocolRevision(
            clause_id="GD-DRAFT-1",
            clause_family_id="FAM-D",
            revision_id="REV-DRAFT",
            protocol_code="DRAFT-01",
            title="草稿规程",
            region_code="CN-EC-JS",
            clearance_tier="PROVINCIAL",
            substation="梅里变电站",
            voltage_kv=500,
            equipment_tags=(),
            effective_from="2026-01-01T00:00:00+08:00",
            effective_to=None,
            status="DRAFT",
            revoked_at=None,
            superseded_by=None,
            raw_text="尚未发布的草稿操作步骤。",
            version=1,
        )
        sup_rev = ProtocolRevision(
            clause_id="GD-SUP-1",
            clause_family_id="FAM-S",
            revision_id="REV-OLD",
            protocol_code="SUP-01",
            title="已被替代规程",
            region_code="CN-EC-JS",
            clearance_tier="PROVINCIAL",
            substation="梅里变电站",
            voltage_kv=500,
            equipment_tags=(),
            effective_from="2026-01-01T00:00:00+08:00",
            effective_to=None,
            status="SUPERSEDED",
            revoked_at=None,
            superseded_by="REV-NEW",
            raw_text="已被新版替代的操作步骤。",
            version=1,
        )
        synthetic = RetrievalResult(
            status="OK",
            edition=1,
            config_hash="abc",
            clearance_key="CN-EC-JS|PROVINCIAL",
            authorized_pool_size=2,
            cache_hit=False,
            hits=(
                RetrievedClauseHit(draft_rev, 4.0, 0.5, 1, 1, 0.02, 0.5, ()),
                RetrievedClauseHit(sup_rev, 3.0, 0.4, 2, 2, 0.01, 0.5, ()),
            ),
            diagnostics={},
        )
        filtered = self.guard.filter_at_operation_time(synthetic, "2026-10-15T09:30:00+08:00")
        counts = self.guard.count_drops_by_reason(filtered)
        self.assertEqual(counts.get("DRAFT_NOT_RELEASED"), 1)
        self.assertEqual(counts.get("SUPERSEDED_STATUS"), 1)

    def test_upstream_empty_retrieval_propagates_status_cleanly(self) -> None:
        """Empty upstream RetrievalResult passes through as UPSTREAM_<status> with zero crashes."""
        empty_ret = RetrievalResult(
            status="AUTHORIZED_SET_EMPTY",
            edition=self.snapshot.edition,
            config_hash=self.snapshot.config_hash,
            clearance_key="CN-NW|PREFECTURAL",
            authorized_pool_size=0,
            cache_hit=False,
            hits=(),
            diagnostics={},
        )
        filtered = self.guard.filter_at_operation_time(empty_ret, "2026-10-15T09:30:00+08:00")
        self.assertEqual(filtered.status, "UPSTREAM_AUTHORIZED_SET_EMPTY")
        self.assertFalse(filtered.has_valid_candidates)


if __name__ == "__main__":
    unittest.main()
