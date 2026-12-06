"""Zero-unauthorized / zero-revoked compliance auditor, WAL ledger writer, and atomic JSON exporter."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from grid_rag_sentinel.core import ProtocolWalDatabase, write_json_atomic
from grid_rag_sentinel.dispatch_turn_parser.contracts import ResolvedDispatchQuery
from grid_rag_sentinel.evidence_span_checker.contracts import GroundedComplianceAnswer
from grid_rag_sentinel.protocol_chain_store.contracts import (
    EditionSnapshot,
    parse_iso_timestamp,
)
from grid_rag_sentinel.region_clearance_gate.contracts import PrunedCorpusResult
from grid_rag_sentinel.revoked_clause_drop.contracts import LifecycleFilterResult
from grid_rag_sentinel.substation_rag_fetch.contracts import RetrievalResult

from .contracts import (
    ComplianceAuditRecord,
    ComplianceBreachDetail,
    ComplianceVerificationReport,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ComplianceLedgerAuditor:
    """Verifies zero-unauthorized and zero-revoked invariants and persists WAL audit entries."""

    def __init__(self, db: ProtocolWalDatabase) -> None:
        self.db = db

    def verify_zero_breach(
        self,
        snapshot: EditionSnapshot,
        pruned: PrunedCorpusResult,
        retrieval: RetrievalResult,
        lifecycle: LifecycleFilterResult,
        answer: GroundedComplianceAnswer,
    ) -> tuple[bool, tuple[ComplianceBreachDetail, ...]]:
        """Independently check clearance, revocation, span verbatimness, and edition propagation."""
        breaches: list[ComplianceBreachDetail] = []

        # 1. Version and config_hash consistency across M3 -> M2 -> M4 -> M5 -> M6.
        editions = {
            snapshot.edition,
            pruned.edition,
            retrieval.edition,
            lifecycle.edition,
            answer.edition,
        }
        hashes = {
            snapshot.config_hash,
            pruned.config_hash,
            retrieval.config_hash,
            lifecycle.config_hash,
            answer.config_hash,
        }
        if len(editions) != 1 or len(hashes) != 1:
            breaches.append(
                ComplianceBreachDetail(
                    check_name="EDITION_HASH_CONSISTENCY",
                    clause_id="*",
                    revision_id="*",
                    detail=f"Inconsistent edition/config_hash across stages: editions={sorted(editions)}",
                )
            )

        authorized_set = set(pruned.authorized_keys())
        dropped_set = {(d.clause_id, d.revision_id) for d in lifecycle.dropped_clauses}
        snapshot_rev_map = {(r.clause_id, r.revision_id): r for r in snapshot.revisions}
        try:
            op_dt = parse_iso_timestamp(answer.operation_at)
        except ValueError:
            op_dt = None

        # 2. Verify every cited sentence obeys regional ACL, temporal validity, and exact span match.
        for sent in answer.sentences:
            key = (sent.clause_id, sent.revision_id)
            if key not in authorized_set:
                breaches.append(
                    ComplianceBreachDetail(
                        check_name="ZERO_UNAUTHORIZED_CITATION",
                        clause_id=sent.clause_id,
                        revision_id=sent.revision_id,
                        detail="Cited clause is outside dispatcher's M2 authorized clearance set.",
                    )
                )
            if key in dropped_set:
                breaches.append(
                    ComplianceBreachDetail(
                        check_name="ZERO_REVOKED_CITATION",
                        clause_id=sent.clause_id,
                        revision_id=sent.revision_id,
                        detail="Cited clause was marked dropped by M5 lifecycle guard.",
                    )
                )
            rev = snapshot_rev_map.get(key)
            if rev is None:
                breaches.append(
                    ComplianceBreachDetail(
                        check_name="CLAUSE_EXISTS_IN_SNAPSHOT",
                        clause_id=sent.clause_id,
                        revision_id=sent.revision_id,
                        detail="Cited clause does not exist in WAL edition snapshot.",
                    )
                )
                continue
            if rev.status != "ACTIVE":
                breaches.append(
                    ComplianceBreachDetail(
                        check_name="ZERO_REVOKED_CITATION",
                        clause_id=sent.clause_id,
                        revision_id=sent.revision_id,
                        detail=f"Cited clause has non-active status {rev.status}.",
                    )
                )
            if op_dt is not None:
                if rev.revoked_at is not None:
                    rev_dt = parse_iso_timestamp(rev.revoked_at)
                    if rev_dt is not None and rev_dt <= op_dt:
                        breaches.append(
                            ComplianceBreachDetail(
                                check_name="ZERO_REVOKED_CITATION",
                                clause_id=sent.clause_id,
                                revision_id=sent.revision_id,
                                detail=f"Cited clause was revoked at {rev.revoked_at} <= operation_at.",
                            )
                        )
                start_dt = parse_iso_timestamp(rev.effective_from)
                end_dt = parse_iso_timestamp(rev.effective_to)
                if start_dt is not None and op_dt < start_dt:
                    breaches.append(
                        ComplianceBreachDetail(
                            check_name="TEMPORAL_EFFECTIVE_BOUND",
                            clause_id=sent.clause_id,
                            revision_id=sent.revision_id,
                            detail=f"Cited clause not yet effective at {answer.operation_at}.",
                        )
                    )
                if end_dt is not None and op_dt >= end_dt:
                    breaches.append(
                        ComplianceBreachDetail(
                            check_name="TEMPORAL_EFFECTIVE_BOUND",
                            clause_id=sent.clause_id,
                            revision_id=sent.revision_id,
                            detail=f"Cited clause expired before {answer.operation_at}.",
                        )
                    )
            if not sent.exact_match_verified or rev.raw_text[sent.char_start : sent.char_end] != sent.quoted_text:
                breaches.append(
                    ComplianceBreachDetail(
                        check_name="VERBATIM_SPAN_INTEGRITY",
                        clause_id=sent.clause_id,
                        revision_id=sent.revision_id,
                        detail=f"Sentence span [{sent.char_start}:{sent.char_end}] failed verbatim check.",
                    )
                )

        # 3. Verify retrieval hits never escaped M2 authorized set.
        for hit in retrieval.hits:
            hit_key = (hit.revision.clause_id, hit.revision.revision_id)
            if hit_key not in authorized_set:
                breaches.append(
                    ComplianceBreachDetail(
                        check_name="RETRIEVAL_ACL_CONTAINMENT",
                        clause_id=hit.revision.clause_id,
                        revision_id=hit.revision.revision_id,
                        detail="Retrieval result leaked a clause outside M2 authorized set.",
                    )
                )

        return (len(breaches) == 0), tuple(breaches)

    def record_audit(
        self,
        snapshot: EditionSnapshot,
        parsed_query: ResolvedDispatchQuery,
        pruned: PrunedCorpusResult,
        retrieval: RetrievalResult,
        lifecycle: LifecycleFilterResult,
        answer: GroundedComplianceAnswer,
    ) -> ComplianceVerificationReport:
        """Audit the pipeline execution and persist the report atomically into SQLite WAL."""
        zero_breach, breaches = self.verify_zero_breach(
            snapshot=snapshot,
            pruned=pruned,
            retrieval=retrieval,
            lifecycle=lifecycle,
            answer=answer,
        )
        audit_id = f"AUD-{uuid.uuid4().hex[:12].upper()}"
        created_at = _utc_now_iso()
        record = ComplianceAuditRecord(
            audit_id=audit_id,
            session_id=parsed_query.session_id,
            dispatcher_id=pruned.principal.dispatcher_id,
            dispatcher_region=pruned.principal.region_code,
            dispatcher_tier=pruned.principal.clearance_tier,
            edition=snapshot.edition,
            config_hash=snapshot.config_hash,
            operation_at=answer.operation_at,
            decision_status=answer.decision_status,
            refusal_reason=answer.refusal_reason,
            cited_clause_ids=answer.cited_clause_ids,
            dropped_revoked_count=len(lifecycle.dropped_clauses),
            unauthorized_blocked_count=len(pruned.blocked_revisions),
            zero_breach_verified=zero_breach,
            breaches=breaches,
            created_at=created_at,
        )
        report = ComplianceVerificationReport(
            audit_record=record,
            parsed_query=parsed_query.to_dict(),
            clearance_summary=pruned.to_dict(),
            retrieval_summary=retrieval.to_dict(),
            lifecycle_summary=lifecycle.to_dict(),
            grounded_answer=answer.to_dict(),
        )

        def _insert(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO compliance_audit_log (
                    audit_id, session_id, dispatcher_id, dispatcher_region, dispatcher_tier,
                    edition, config_hash, operation_at, decision_status, cited_clause_ids_json,
                    dropped_revoked_count, unauthorized_blocked_count, zero_breach_verified,
                    report_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.audit_id,
                    record.session_id,
                    record.dispatcher_id,
                    record.dispatcher_region,
                    record.dispatcher_tier,
                    record.edition,
                    record.config_hash,
                    record.operation_at,
                    record.decision_status,
                    json.dumps(list(record.cited_clause_ids), ensure_ascii=False),
                    record.dropped_revoked_count,
                    record.unauthorized_blocked_count,
                    1 if record.zero_breach_verified else 0,
                    json.dumps(report.to_dict(), ensure_ascii=False, sort_keys=True),
                    record.created_at,
                ),
            )

        self.db.run_write_transaction(_insert)
        return report

    def fetch_recent_audits(self, limit: int = 20) -> list[dict[str, Any]]:
        """Query recent compliance audit records from SQLite WAL."""
        cap = max(1, min(200, int(limit)))
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT audit_id, session_id, dispatcher_id, dispatcher_region, dispatcher_tier,
                       edition, config_hash, operation_at, decision_status, cited_clause_ids_json,
                       dropped_revoked_count, unauthorized_blocked_count, zero_breach_verified, created_at
                FROM compliance_audit_log
                ORDER BY created_at DESC, audit_id DESC
                LIMIT ?
                """,
                (cap,),
            ).fetchall()
            return [
                {
                    "audit_id": str(r["audit_id"]),
                    "session_id": str(r["session_id"]),
                    "dispatcher_id": str(r["dispatcher_id"]),
                    "dispatcher_region": str(r["dispatcher_region"]),
                    "dispatcher_tier": str(r["dispatcher_tier"]),
                    "edition": int(r["edition"]),
                    "config_hash": str(r["config_hash"]),
                    "operation_at": str(r["operation_at"]),
                    "decision_status": str(r["decision_status"]),
                    "cited_clause_ids": json.loads(str(r["cited_clause_ids_json"])),
                    "dropped_revoked_count": int(r["dropped_revoked_count"]),
                    "unauthorized_blocked_count": int(r["unauthorized_blocked_count"]),
                    "zero_breach_verified": bool(r["zero_breach_verified"]),
                    "created_at": str(r["created_at"]),
                }
                for r in rows
            ]

    def fetch_audit_report(self, audit_id: str) -> dict[str, Any] | None:
        """Retrieve a full serialized compliance report by audit_id."""
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT report_json FROM compliance_audit_log WHERE audit_id = ?",
                (audit_id,),
            ).fetchone()
            if row is None:
                return None
            return json.loads(str(row["report_json"]))

    def export_report_atomic(
        self, report: ComplianceVerificationReport, target_path: str | Path
    ) -> Path:
        """Atomically export a compliance verification report to disk as UTF-8 JSON."""
        return write_json_atomic(target_path, report.to_dict())
