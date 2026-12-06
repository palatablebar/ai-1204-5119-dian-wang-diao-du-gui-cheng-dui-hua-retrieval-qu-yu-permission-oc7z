"""Unit tests for M6 evidence_span_checker."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from grid_rag_sentinel.core import ProtocolWalDatabase
from grid_rag_sentinel.dispatch_turn_parser import DispatchTurnParserService
from grid_rag_sentinel.evidence_span_checker import (
    EvidenceSpanCheckerService,
    EvidenceSpanCheckError,
    GroundedComplianceAnswer,
    VerifiedEvidenceSentence,
)
from grid_rag_sentinel.protocol_chain_store import ProtocolChainStoreService
from grid_rag_sentinel.region_clearance_gate import (
    ClearancePrincipal,
    RegionClearanceGateService,
)
from grid_rag_sentinel.revoked_clause_drop import (
    LifecycleFilterResult,
    RevokedClauseDropService,
)
from grid_rag_sentinel.substation_rag_fetch import SubstationRagFetchService

SAMPLE_DATASET = Path(__file__).resolve().parents[1] / "sample_data" / "grid_protocols_normal.json"


class TestEvidenceSpanChecker(unittest.TestCase):
    """Tests for sentence-level verbatim span verification and mandatory refusal semantics."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_m6_")
        self.db = ProtocolWalDatabase(Path(self._tmp.name) / "m6.db")
        self.store = ProtocolChainStoreService(db=self.db)
        self.snapshot = self.store.seed_from_dataset(SAMPLE_DATASET)
        self.parser = DispatchTurnParserService()
        self.gate = RegionClearanceGateService()
        self.retriever = SubstationRagFetchService()
        self.guard = RevokedClauseDropService()
        self.checker = EvidenceSpanCheckerService()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_synthesizes_grounded_answer_with_verbatim_character_offsets(self) -> None:
        """Every emitted sentence slices verbatim from the active protocol's raw_text."""
        principal = ClearancePrincipal("OP-JS-042", "CN-EC-JS", "PROVINCIAL")
        query = self.parser.parse_turns(
            "M6-01",
            [
                "准备对梅里500kV变电站Ⅰ母执行冷备用转检修。",
                "该站上述母线合接地刀闸前有哪些保护压板与二次空开要求？",
            ],
        )
        pruned = self.gate.prune_for_dispatcher(principal, self.snapshot)
        retrieval = self.retriever.retrieve(query, pruned)
        lifecycle = self.guard.filter_at_operation_time(
            retrieval, "2026-10-15T09:30:00+08:00", snapshot=self.snapshot
        )
        answer = self.checker.synthesize_answer(query, lifecycle)

        self.assertEqual(answer.decision_status, "ANSWERED_GROUNDED")
        self.assertIsNone(answer.refusal_reason)
        self.assertTrue(answer.all_spans_verbatim_verified)
        self.assertGreaterEqual(len(answer.sentences), 1)
        self.assertTrue(self.checker.verify_answer_integrity(answer, lifecycle))

        rev_map = {
            (c.revision.clause_id, c.revision.revision_id): c.revision
            for c in lifecycle.valid_candidates
        }
        for sent in answer.sentences:
            raw = rev_map[(sent.clause_id, sent.revision_id)].raw_text
            self.assertEqual(raw[sent.char_start : sent.char_end], sent.quoted_text)

    def test_forces_refusal_when_authorized_set_is_empty(self) -> None:
        """Zero authorized clauses triggers mandatory REFUSED_AUTHORIZED_SET_EMPTY."""
        query = self.parser.parse_turns("M6-02", ["查询特高压黑启动电源恢复规程"])
        empty_lifecycle = LifecycleFilterResult(
            status="UPSTREAM_AUTHORIZED_SET_EMPTY",
            operation_at="2026-10-15T09:30:00+08:00",
            edition=self.snapshot.edition,
            config_hash=self.snapshot.config_hash,
            valid_candidates=(),
            dropped_clauses=(),
            blocked_obsolete_alerts=(),
        )
        answer = self.checker.synthesize_answer(query, empty_lifecycle)
        self.assertTrue(answer.is_refused)
        self.assertEqual(answer.refusal_reason, "REFUSED_AUTHORIZED_SET_EMPTY")
        self.assertEqual(len(answer.sentences), 0)
        self.assertIn("拒答", answer.answer_text)

    def test_forces_refusal_when_all_candidates_revoked_or_future(self) -> None:
        """All hits dropped by M5 triggers REFUSED_ALL_CLAUSES_REVOKED_OR_INACTIVE."""
        query = self.parser.parse_turns("M6-03", ["梅里变电站一键顺控远方合接地刀闸"])
        revoked_lifecycle = LifecycleFilterResult(
            status="ALL_HITS_REVOKED_OR_INACTIVE",
            operation_at="2026-10-15T09:30:00+08:00",
            edition=self.snapshot.edition,
            config_hash=self.snapshot.config_hash,
            valid_candidates=(),
            dropped_clauses=(),
            blocked_obsolete_alerts=("已阻断未生效规程 苏电调规〔2027〕01号",),
        )
        answer = self.checker.synthesize_answer(query, revoked_lifecycle)
        self.assertTrue(answer.is_refused)
        self.assertEqual(answer.refusal_reason, "REFUSED_ALL_CLAUSES_REVOKED_OR_INACTIVE")
        self.assertIn("苏电调规〔2027〕01号", answer.answer_text)

    def test_forces_refusal_on_empty_query_intent(self) -> None:
        """Blank or punctuation-only query produces REFUSED_EMPTY_QUERY."""
        query = self.parser.parse_turns("M6-04", ["   ；；；  "])
        lifecycle = LifecycleFilterResult(
            status="UPSTREAM_EMPTY_QUERY_INTENT",
            operation_at="2026-10-15T09:30:00+08:00",
            edition=1,
            config_hash="abc",
            valid_candidates=(),
            dropped_clauses=(),
            blocked_obsolete_alerts=(),
        )
        answer = self.checker.synthesize_answer(query, lifecycle)
        self.assertEqual(answer.refusal_reason, "REFUSED_EMPTY_QUERY")

    def test_verify_answer_integrity_detects_tampered_quote_or_offset(self) -> None:
        """Tampering with quoted_text or char offsets raises EvidenceSpanCheckError."""
        principal = ClearancePrincipal("OP-JS-042", "CN-EC-JS", "PROVINCIAL")
        query = self.parser.parse_turns("M6-05", ["梅里500kV变电站2号主变中性点接地刀闸操作"])
        pruned = self.gate.prune_for_dispatcher(principal, self.snapshot)
        retrieval = self.retriever.retrieve(query, pruned)
        lifecycle = self.guard.filter_at_operation_time(
            retrieval, "2026-10-15T09:30:00+08:00", snapshot=self.snapshot
        )
        valid_cand = lifecycle.valid_candidates[0]
        tampered = GroundedComplianceAnswer(
            session_id="M6-05",
            edition=lifecycle.edition,
            config_hash=lifecycle.config_hash,
            operation_at=lifecycle.operation_at,
            decision_status="ANSWERED_GROUNDED",
            refusal_reason=None,
            answer_text="伪造条文",
            sentences=(
                VerifiedEvidenceSentence(
                    sentence_index=1,
                    clause_id=valid_cand.revision.clause_id,
                    revision_id=valid_cand.revision.revision_id,
                    protocol_code=valid_cand.revision.protocol_code,
                    region_code=valid_cand.revision.region_code,
                    clearance_tier=valid_cand.revision.clearance_tier,
                    char_start=0,
                    char_end=12,
                    quoted_text="篡改后的非原文倒闸操作指令",
                    rendered_sentence="1. 篡改后的非原文倒闸操作指令",
                    exact_match_verified=True,
                    matched_terms=(),
                ),
            ),
            all_spans_verbatim_verified=True,
            cited_clause_ids=(valid_cand.revision.clause_id,),
            cited_revision_ids=(f"{valid_cand.revision.clause_id}/{valid_cand.revision.revision_id}",),
            obsolete_interception_notices=(),
        )
        with self.assertRaises(EvidenceSpanCheckError):
            self.checker.verify_answer_integrity(tampered, lifecycle)

    def test_verify_custom_span_bounds_checking(self) -> None:
        """verify_custom_span rejects out-of-bounds and mismatched substrings."""
        raw = "严禁在中性点不接地状态下切合空载主变。"
        self.assertTrue(self.checker.verify_custom_span(raw, 0, 10, "严禁在中性点不接地状"))
        self.assertFalse(self.checker.verify_custom_span(raw, -1, 5, "严禁在中性"))
        self.assertFalse(self.checker.verify_custom_span(raw, 5, 5, ""))
        self.assertFalse(self.checker.verify_custom_span(raw, 0, 10, "允许在中性点不接地状"))

    def test_summarize_citations_returns_structured_offsets(self) -> None:
        """summarize_citations exports sentence indices, revision IDs, and character spans."""
        principal = ClearancePrincipal("OP-SZ-019", "CN-EC-JS-SZ", "PREFECTURAL")
        query = self.parser.parse_turns("M6-07", ["车坊220kV变电站车梅2431线合环相角差"])
        pruned = self.gate.prune_for_dispatcher(principal, self.snapshot)
        retrieval = self.retriever.retrieve(query, pruned)
        lifecycle = self.guard.filter_at_operation_time(
            retrieval, "2026-10-15T10:00:00+08:00", snapshot=self.snapshot
        )
        answer = self.checker.synthesize_answer(query, lifecycle)
        summary = self.checker.summarize_citations(answer)
        self.assertGreaterEqual(len(summary), 1)
        self.assertTrue(all(item["verified"] for item in summary))
        self.assertEqual(summary[0]["clause_id"], "GD-EC-JS-SZ-220-01")


if __name__ == "__main__":
    unittest.main()
