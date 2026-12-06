"""Unit tests for M7 grid_compliance_log."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from grid_rag_sentinel.core import ProtocolWalDatabase
from grid_rag_sentinel.evidence_span_checker import (
    GroundedComplianceAnswer,
    VerifiedEvidenceSentence,
)
from grid_rag_sentinel.grid_compliance_log import (
    CompliancePipelineRequest,
    GridComplianceLogService,
)
from grid_rag_sentinel.region_clearance_gate import ClearancePrincipal

SAMPLE_DATASET = Path(__file__).resolve().parents[1] / "sample_data" / "grid_protocols_normal.json"


class TestGridComplianceLog(unittest.TestCase):
    """Tests for compliance audit ledger WAL persistence, atomic export, and zero-breach checks."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_m7_")
        self.db_path = Path(self._tmp.name) / "m7.db"
        self.db = ProtocolWalDatabase(self.db_path)
        self.service = GridComplianceLogService(db=self.db)
        self.service.protocol_store.seed_from_dataset(SAMPLE_DATASET)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_executes_full_compliance_query_and_persists_wal_audit_record(self) -> None:
        """Full pipeline emits zero-breach grounded report and persists audit record in SQLite WAL."""
        req = CompliancePipelineRequest(
            session_id="M7-SESSION-01",
            dispatcher_id="OP-JS-042",
            dispatcher_region="CN-EC-JS",
            dispatcher_tier="PROVINCIAL",
            operation_at="2026-10-15T09:30:00+08:00",
            turns=(
                "准备对梅里500kV变电站Ⅰ母执行冷备用转检修。",
                "该站上述母线合接地刀闸前需执行哪些二次空开及保护压板步骤？",
            ),
        )
        report = self.service.execute_compliance_query(req)
        self.assertEqual(report.audit_record.decision_status, "ANSWERED_GROUNDED")
        self.assertTrue(report.audit_record.zero_breach_verified)
        self.assertEqual(len(report.audit_record.breaches), 0)
        self.assertIn("GD-EC-JS-500-01", report.audit_record.cited_clause_ids)

        loaded = self.service.get_audit_report(report.audit_record.audit_id)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded["audit_record"]["session_id"], "M7-SESSION-01")

    def test_atomic_json_export_writes_valid_complete_report(self) -> None:
        """export_report atomically writes UTF-8 JSON with no leftover temporary files."""
        export_dir = Path(self._tmp.name) / "exports"
        target_file = export_dir / "compliance_report.json"
        req = CompliancePipelineRequest(
            session_id="M7-EXPORT-01",
            dispatcher_id="OP-SZ-019",
            dispatcher_region="CN-EC-JS-SZ",
            dispatcher_tier="PREFECTURAL",
            operation_at="2026-10-15T10:00:00+08:00",
            turns=("车坊220kV变电站车梅2431线合环倒负荷限额要求",),
        )
        report = self.service.execute_compliance_query(req, export_path=target_file)
        self.assertTrue(target_file.is_file())
        parsed = json.loads(target_file.read_text(encoding="utf-8"))
        self.assertEqual(parsed["audit_record"]["audit_id"], report.audit_record.audit_id)
        leftover_tmps = list(export_dir.glob("*.tmp"))
        self.assertEqual(leftover_tmps, [])

    def test_zero_breach_verifier_catches_unauthorized_and_revoked_citations(self) -> None:
        """Auditor flags breaches if an answer somehow cites an unauthorized or revoked clause."""
        snap = self.service.protocol_store.get_snapshot()
        principal = ClearancePrincipal("OP-SZ-019", "CN-EC-JS-SZ", "PREFECTURAL")
        pruned = self.service.clearance_gate.prune_for_dispatcher(principal, snap)
        parsed = self.service.turn_parser.parse_turns("M7-BREACH", ["车坊变电站"])
        retrieval = self.service.rag_fetch.retrieve(parsed, pruned)
        lifecycle = self.service.lifecycle_drop.filter_at_operation_time(
            retrieval, "2026-10-15T10:00:00+08:00", snapshot=snap
        )

        # Fabricate an answer citing a NATIONAL secret clause and a REVOKED 2024 clause.
        bad_answer = GroundedComplianceAnswer(
            session_id="M7-BREACH",
            edition=snap.edition,
            config_hash=snap.config_hash,
            operation_at="2026-10-15T10:00:00+08:00",
            decision_status="ANSWERED_GROUNDED",
            refusal_reason=None,
            answer_text="越权且废止引用",
            sentences=(
                VerifiedEvidenceSentence(
                    sentence_index=1,
                    clause_id="GD-NAT-BLACKSTART-01",
                    revision_id="REV-2026-01",
                    protocol_code="国调机密规〔2026〕01号",
                    region_code="CN",
                    clearance_tier="NATIONAL",
                    char_start=0,
                    char_end=10,
                    quoted_text="特高压直流双极闭锁导",
                    rendered_sentence="1. 越权引用",
                    exact_match_verified=True,
                    matched_terms=(),
                ),
                VerifiedEvidenceSentence(
                    sentence_index=2,
                    clause_id="GD-EC-JS-500-01",
                    revision_id="REV-2024-01",
                    protocol_code="苏电调规〔2024〕18号",
                    region_code="CN-EC-JS",
                    clearance_tier="PROVINCIAL",
                    char_start=0,
                    char_end=10,
                    quoted_text="梅里500kV变电站",
                    rendered_sentence="2. 废止引用",
                    exact_match_verified=True,
                    matched_terms=(),
                ),
            ),
            all_spans_verbatim_verified=True,
            cited_clause_ids=("GD-NAT-BLACKSTART-01", "GD-EC-JS-500-01"),
            cited_revision_ids=("GD-NAT-BLACKSTART-01/REV-2026-01", "GD-EC-JS-500-01/REV-2024-01"),
            obsolete_interception_notices=(),
        )
        ok, breaches = self.service._auditor.verify_zero_breach(
            snapshot=snap,
            pruned=pruned,
            retrieval=retrieval,
            lifecycle=lifecycle,
            answer=bad_answer,
        )
        self.assertFalse(ok)
        check_names = {b.check_name for b in breaches}
        self.assertIn("ZERO_UNAUTHORIZED_CITATION", check_names)
        self.assertIn("ZERO_REVOKED_CITATION", check_names)

    def test_cross_region_refusal_logged_with_zero_breach_true(self) -> None:
        """Blocked cross-region query produces REFUSED decision and passes zero-breach check."""
        req = CompliancePipelineRequest(
            session_id="M7-CROSS-DENY",
            dispatcher_id="OP-SZ-088",
            dispatcher_region="CN-EC-JS-SZ",
            dispatcher_tier="PREFECTURAL",
            operation_at="2026-10-15T14:00:00+08:00",
            turns=("查询瓶窑500kV变电站Ⅱ母旁路代路与特高压黑启动规程",),
        )
        report = self.service.execute_compliance_query(req)
        self.assertEqual(report.audit_record.decision_status, "REFUSED")
        self.assertTrue(report.audit_record.zero_breach_verified)
        self.assertGreater(report.audit_record.unauthorized_blocked_count, 0)
        self.assertEqual(len(report.audit_record.cited_clause_ids), 0)

    def test_list_audit_records_orders_recent_entries_and_respects_limit(self) -> None:
        """list_audit_records returns persisted entries up to requested limit."""
        for idx in range(3):
            req = CompliancePipelineRequest(
                session_id=f"M7-LIST-{idx}",
                dispatcher_id="OP-JS-042",
                dispatcher_region="CN-EC-JS",
                dispatcher_tier="PROVINCIAL",
                operation_at="2026-10-15T10:00:00+08:00",
                turns=("梅里500kV变电站2号主变中性点接地刀闸要求",),
            )
            self.service.execute_compliance_query(req)
        all_rows = self.service.list_audit_records(limit=10)
        limited_rows = self.service.list_audit_records(limit=2)
        self.assertEqual(len(all_rows), 3)
        self.assertEqual(len(limited_rows), 2)

    def test_get_audit_report_returns_none_for_unknown_id(self) -> None:
        """Missing audit_id returns None cleanly."""
        self.assertIsNone(self.service.get_audit_report("AUD-DOES-NOT-EXIST"))

    def test_edition_mismatch_between_stages_flagged_by_auditor(self) -> None:
        """Auditor detects EDITION_HASH_CONSISTENCY violation if snapshot edition drifts from answer."""
        snap = self.service.protocol_store.get_snapshot()
        principal = ClearancePrincipal("OP-JS-042", "CN-EC-JS", "PROVINCIAL")
        pruned = self.service.clearance_gate.prune_for_dispatcher(principal, snap)
        parsed = self.service.turn_parser.parse_turns("M7-DRIFT", ["梅里500kV变电站2号主变中性点"])
        retrieval = self.service.rag_fetch.retrieve(parsed, pruned)
        lifecycle = self.service.lifecycle_drop.filter_at_operation_time(
            retrieval, "2026-10-15T10:00:00+08:00", snapshot=snap
        )
        answer = self.service.span_checker.synthesize_answer(parsed, lifecycle)

        # Advance snapshot edition after answer was synthesized.
        self.service.protocol_store.revoke_revision(
            clause_id="GD-EC-500-TIE-01",
            revision_id="REV-2026-01",
            expected_version=1,
            revoked_at="2026-10-15T12:00:00+08:00",
        )
        newer_snap = self.service.protocol_store.get_snapshot()
        ok, breaches = self.service._auditor.verify_zero_breach(
            snapshot=newer_snap,
            pruned=pruned,
            retrieval=retrieval,
            lifecycle=lifecycle,
            answer=answer,
        )
        self.assertFalse(ok)
        self.assertTrue(any(b.check_name == "EDITION_HASH_CONSISTENCY" for b in breaches))


if __name__ == "__main__":
    unittest.main()
