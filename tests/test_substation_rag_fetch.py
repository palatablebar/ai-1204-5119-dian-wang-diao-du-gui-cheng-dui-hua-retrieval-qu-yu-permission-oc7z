"""Unit tests for M4 substation_rag_fetch (includes , , , )."""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from grid_rag_sentinel.core import ProtocolWalDatabase
from grid_rag_sentinel.dispatch_turn_parser import DispatchTurnParserService
from grid_rag_sentinel.protocol_chain_store import ProtocolChainStoreService
from grid_rag_sentinel.region_clearance_gate import (
    ClearancePrincipal,
    RegionClearanceGateService,
)
from grid_rag_sentinel.substation_rag_fetch import SubstationRagFetchService

SAMPLE_DATASET = Path(__file__).resolve().parents[1] / "sample_data" / "grid_protocols_normal.json"


class TestSubstationRagFetch(unittest.TestCase):
    """Tests for hybrid BM25 + vector RRF retrieval, numerical stability, and empty-set safety."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_m4_")
        self.db = ProtocolWalDatabase(Path(self._tmp.name) / "m4.db")
        self.store = ProtocolChainStoreService(db=self.db)
        self.snapshot = self.store.seed_from_dataset(SAMPLE_DATASET)
        self.parser = DispatchTurnParserService()
        self.gate = RegionClearanceGateService()
        self.retriever = SubstationRagFetchService()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_numerical_stability_extreme_and_constant_scores(self) -> None:
        """Softmax calibration and min-max scaling stay finite under extremes, zeros, and NaN."""
        extreme = self.retriever.calibrate_scores([1e9, 1e9 - 1.0, -1e9], temperature=1.0)
        self.assertTrue(all(math.isfinite(w) and 0.0 <= w <= 1.0 for w in extreme))
        self.assertAlmostEqual(sum(extreme), 1.0, places=6)

        constant = self.retriever.calibrate_scores([5.0, 5.0, 5.0, 5.0], temperature=0.5)
        self.assertEqual(len(constant), 4)
        for w in constant:
            self.assertAlmostEqual(w, 0.25, places=6)

        dirty = self.retriever.normalize_scores([float("nan"), float("inf"), 3.0, 3.0])
        self.assertTrue(all(math.isfinite(v) and 0.0 <= v <= 1.0 for v in dirty))

    def test_rrf_scale_invariance_prevents_bm25_domination(self) -> None:
        """Scaling raw BM25 by 1000x does not alter RRF fused scores or final rank order."""
        keys = [("C1", "R1"), ("C2", "R1"), ("C3", "R1")]
        bm25_base = {("C1", "R1"): 12.0, ("C2", "R1"): 11.5, ("C3", "R1"): 1.0}
        bm25_scaled = {k: v * 1000.0 for k, v in bm25_base.items()}
        vec_scores = {("C1", "R1"): 0.20, ("C2", "R1"): 0.95, ("C3", "R1"): 0.60}

        fused_base = self.retriever.compute_rrf(keys, bm25_base, vec_scores)
        fused_scaled = self.retriever.compute_rrf(keys, bm25_scaled, vec_scores)

        for key in keys:
            self.assertEqual(fused_base[key][0], fused_scaled[key][0])
            self.assertEqual(fused_base[key][1], fused_scaled[key][1])
            self.assertAlmostEqual(fused_base[key][2], fused_scaled[key][2], places=12)

        # C2 ranks #2 lexically and #1 semantically, while C1 ranks #1 lexically and #3 semantically.
        # Under RRF, C2 beats C1 even when raw BM25 is 1000x larger than cosine similarity.
        self.assertGreater(fused_scaled[("C2", "R1")][2], fused_scaled[("C1", "R1")][2])

    def test_empty_authorized_set_safe_semantics_no_fallback(self) -> None:
        """Empty M2 authorized pool returns AUTHORIZED_SET_EMPTY with zero leakage."""
        query = self.parser.parse_turns("S-GUARD_50", ["特高压直流闭锁后国调黑启动恢复步骤"])
        pruned = self.gate.prune_for_dispatcher(
            ClearancePrincipal("OP-OUTSIDE", "CN-NW-GS", "PREFECTURAL"), self.snapshot
        )
        self.assertTrue(pruned.is_authorized_empty)

        result = self.retriever.retrieve(query, pruned)
        self.assertEqual(result.status, "AUTHORIZED_SET_EMPTY")
        self.assertEqual(len(result.hits), 0)
        self.assertEqual(result.authorized_pool_size, 0)

    def test_cache_hit_and_invalidation_after_wal_revocation(self) -> None:
        """Identical query hits cache, then invalidates automatically when WAL edition advances."""
        principal = ClearancePrincipal("OP-JS-042", "CN-EC-JS", "PROVINCIAL")
        query = self.parser.parse_turns(
            "S-CACHE-1",
            ["梅里500kV变电站Ⅰ母冷备用转检修合接地刀闸前如何操作母差保护压板和二次空开？"],
        )
        pruned1 = self.gate.prune_for_dispatcher(principal, self.snapshot)
        first = self.retriever.retrieve(query, pruned1)
        second = self.retriever.retrieve(query, pruned1)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(self.retriever.get_cache_stats().cache_hits, 1)

        # Commit a WAL revocation to advance edition & config_hash.
        self.store.revoke_revision(
            clause_id="GD-EC-JS-500-02",
            revision_id="REV-2026-01",
            expected_version=1,
            revoked_at="2026-10-14T00:00:00+08:00",
        )
        snap2 = self.store.get_snapshot()
        pruned2 = self.gate.prune_for_dispatcher(principal, snap2)
        third = self.retriever.retrieve(query, pruned2)
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.edition, snap2.edition)
        self.assertEqual(self.retriever.get_cache_stats().cache_invalidations, 1)

    def test_cross_region_substation_query_returns_no_relevant_match_for_prefectural_user(self) -> None:
        """Prefectural user asking about Zhejiang substation cannot falsely match Suzhou line."""
        principal = ClearancePrincipal("OP-SZ-088", "CN-EC-JS-SZ", "PREFECTURAL")
        query = self.parser.parse_turns("S-CROSS", ["瓶窑500kV变电站Ⅱ母旁路代路倒闸步骤"])
        pruned = self.gate.prune_for_dispatcher(principal, self.snapshot)
        result = self.retriever.retrieve(query, pruned)
        self.assertEqual(result.status, "NO_RELEVANT_AUTHORIZED_MATCH")
        self.assertEqual(len(result.hits), 0)

    def test_batch_retrieval_matches_single_retrieval_invariance(self) -> None:
        """Batch retrieval for distinct dispatchers preserves single-query equivalence."""
        q_js = self.parser.parse_turns("B-1", ["梅里500kV变电站2号主变中性点接地刀闸操作顺序"])
        q_sz = self.parser.parse_turns("B-2", ["车坊220kV变电站车梅2431线合环相角差限额"])
        p_js = self.gate.prune_for_dispatcher(
            ClearancePrincipal("OP-JS", "CN-EC-JS", "PROVINCIAL"), self.snapshot
        )
        p_sz = self.gate.prune_for_dispatcher(
            ClearancePrincipal("OP-SZ", "CN-EC-JS-SZ", "PREFECTURAL"), self.snapshot
        )
        fresh_single_svc = SubstationRagFetchService()
        s1 = fresh_single_svc.retrieve(q_js, p_js)
        s2 = fresh_single_svc.retrieve(q_sz, p_sz)

        fresh_batch_svc = SubstationRagFetchService()
        b1, b2 = fresh_batch_svc.retrieve_batch([q_js, q_sz], [p_js, p_sz])
        self.assertEqual(
            [(h.revision.clause_id, h.revision.revision_id) for h in s1.hits],
            [(h.revision.clause_id, h.revision.revision_id) for h in b1.hits],
        )
        self.assertEqual(
            [(h.revision.clause_id, h.revision.revision_id) for h in s2.hits],
            [(h.revision.clause_id, h.revision.revision_id) for h in b2.hits],
        )

    def test_empty_query_intent_returns_safe_empty_status(self) -> None:
        """Punctuation-only query returns EMPTY_QUERY_INTENT without raising."""
        principal = ClearancePrincipal("OP-JS-042", "CN-EC-JS", "PROVINCIAL")
        query = self.parser.parse_turns("S-EMPTY", ["   ；；；   "])
        pruned = self.gate.prune_for_dispatcher(principal, self.snapshot)
        result = self.retriever.retrieve(query, pruned)
        self.assertEqual(result.status, "EMPTY_QUERY_INTENT")
        self.assertEqual(len(result.hits), 0)


if __name__ == "__main__":
    unittest.main()
