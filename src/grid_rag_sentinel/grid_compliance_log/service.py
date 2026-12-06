"""Public service facade for M7 grid_compliance_log and end-to-end compliance pipeline."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from grid_rag_sentinel.core import ProtocolWalDatabase
from grid_rag_sentinel.dispatch_turn_parser.service import DispatchTurnParserService
from grid_rag_sentinel.evidence_span_checker.service import EvidenceSpanCheckerService
from grid_rag_sentinel.protocol_chain_store.service import ProtocolChainStoreService
from grid_rag_sentinel.region_clearance_gate.contracts import ClearancePrincipal
from grid_rag_sentinel.region_clearance_gate.service import RegionClearanceGateService
from grid_rag_sentinel.revoked_clause_drop.service import RevokedClauseDropService
from grid_rag_sentinel.substation_rag_fetch.service import SubstationRagFetchService

from .contracts import (
    CompliancePipelineRequest,
    ComplianceVerificationReport,
)
from .ledger_auditor import ComplianceLedgerAuditor


class GridComplianceLogService:
    """Top-level compliance ledger service orchestrating M1..M7 and atomic JSON export."""

    def __init__(
        self,
        db: ProtocolWalDatabase,
        runtime_config: dict[str, Any] | None = None,
    ) -> None:
        cfg = runtime_config or {}
        self.db = db
        self._auditor = ComplianceLedgerAuditor(db=db)
        self.turn_parser = DispatchTurnParserService()
        self.protocol_store = ProtocolChainStoreService(
            db=db,
            retrieval_config=cfg.get("retrieval", {}),
        )
        self.clearance_gate = RegionClearanceGateService(
            clearance_config=cfg.get("clearance", {}),
        )
        self.rag_fetch = SubstationRagFetchService(
            retrieval_config=cfg.get("retrieval", {}),
        )
        self.lifecycle_drop = RevokedClauseDropService()
        self.span_checker = EvidenceSpanCheckerService(
            evidence_config=cfg.get("evidence", {}),
        )

    def execute_compliance_query(
        self,
        request: CompliancePipelineRequest,
        export_path: str | Path | None = None,
    ) -> ComplianceVerificationReport:
        """Execute M1->M3->M2->M4->M5->M6->M7 with WAL edition propagation and audit logging."""
        parsed = self.turn_parser.parse_turns(
            session_id=request.session_id,
            raw_turns=request.turns,
        )
        snapshot = self.protocol_store.get_snapshot()
        principal = ClearancePrincipal(
            dispatcher_id=request.dispatcher_id,
            region_code=request.dispatcher_region,
            clearance_tier=request.dispatcher_tier,
        )
        pruned = self.clearance_gate.prune_for_dispatcher(
            principal=principal,
            snapshot=snapshot,
        )
        retrieval = self.rag_fetch.retrieve(
            query=parsed,
            pruned=pruned,
            top_k=request.top_k,
        )
        lifecycle = self.lifecycle_drop.filter_at_operation_time(
            retrieval=retrieval,
            operation_at=request.operation_at,
            snapshot=snapshot,
        )
        answer = self.span_checker.synthesize_answer(
            query=parsed,
            lifecycle=lifecycle,
        )
        report = self._auditor.record_audit(
            snapshot=snapshot,
            parsed_query=parsed,
            pruned=pruned,
            retrieval=retrieval,
            lifecycle=lifecycle,
            answer=answer,
        )
        if export_path is not None:
            self._auditor.export_report_atomic(report, export_path)
        return report

    def list_audit_records(self, limit: int = 20) -> list[dict[str, Any]]:
        """List recent compliance audit rows persisted in SQLite WAL."""
        return self._auditor.fetch_recent_audits(limit=limit)

    def get_audit_report(self, audit_id: str) -> dict[str, Any] | None:
        """Fetch a full persisted compliance verification report by audit_id."""
        return self._auditor.fetch_audit_report(audit_id)

    def export_report(
        self, report: ComplianceVerificationReport, target_path: str | Path
    ) -> Path:
        """Atomically write a compliance report JSON file."""
        return self._auditor.export_report_atomic(report, target_path)
