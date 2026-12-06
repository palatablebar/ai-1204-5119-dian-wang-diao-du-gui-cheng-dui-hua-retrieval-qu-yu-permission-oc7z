"""Command-line interface for grid_rag_sentinel (demo, degraded, query, revoke-protocol)."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from grid_rag_sentinel.core import ProtocolWalDatabase, load_runtime_config
from grid_rag_sentinel.grid_compliance_log.contracts import CompliancePipelineRequest
from grid_rag_sentinel.grid_compliance_log.service import GridComplianceLogService
from grid_rag_sentinel.protocol_chain_store.contracts import (
    EffectivePeriodOverlapError,
    OptimisticLockError,
    ProtocolRevision,
    ProtocolValidationError,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
NORMAL_SAMPLE_PATH = PROJECT_ROOT / "sample_data" / "grid_protocols_normal.json"
DEGRADED_SAMPLE_PATH = PROJECT_ROOT / "sample_data" / "grid_dispatch_degraded.json"


def _build_service(
    db_path: Path,
    config_path: str | None = None,
    seed_path: Path | None = None,
) -> GridComplianceLogService:
    cfg = load_runtime_config(config_path)
    storage_cfg = cfg.get("storage", {})
    db = ProtocolWalDatabase(
        db_path=db_path,
        busy_timeout_ms=int(storage_cfg.get("busy_timeout_ms", 5000)),
        max_lock_retries=int(storage_cfg.get("max_lock_retries", 5)),
        wal_synchronous=str(storage_cfg.get("wal_synchronous", "NORMAL")),
    )
    service = GridComplianceLogService(db=db, runtime_config=cfg)
    if seed_path is not None and seed_path.is_file():
        service.protocol_store.seed_from_dataset(seed_path)
    return service


def run_demo_scenario(
    db_path: Path | None = None,
    config_path: str | None = None,
) -> dict[str, Any]:
    """Run normal multi-turn dispatch protocol queries and WAL edition revocation propagation."""
    normal_payload = json.loads(NORMAL_SAMPLE_PATH.read_text(encoding="utf-8"))

    def _execute(active_db: Path) -> dict[str, Any]:
        service = _build_service(active_db, config_path=config_path, seed_path=NORMAL_SAMPLE_PATH)
        initial_snap = service.protocol_store.get_snapshot()
        reports: list[dict[str, Any]] = []
        for q_item in normal_payload.get("demo_queries", ()):
            req = CompliancePipelineRequest.from_dict(q_item)
            report = service.execute_compliance_query(req)
            reports.append(report.to_dict())

        # Demonstrate live revocation propagation: revoke GD-EC-JS-SZ-220-01/REV-2026-01 and re-query.
        pre_cache = service.rag_fetch.get_cache_stats().to_dict()
        _, next_edition, next_hash = service.protocol_store.revoke_revision(
            clause_id="GD-EC-JS-SZ-220-01",
            revision_id="REV-2026-01",
            expected_version=1,
            revoked_at="2026-10-15T09:00:00+08:00",
            reason="Demo emergency suspension of 220kV loop closing clause",
        )
        post_revoke_req = CompliancePipelineRequest.from_dict(normal_payload["demo_queries"][1])
        post_revoke_report = service.execute_compliance_query(post_revoke_req)
        post_cache = service.rag_fetch.get_cache_stats().to_dict()

        return {
            "mode": "demo",
            "wal_journal_mode": service.db.read_journal_mode(),
            "initial_edition": initial_snap.edition,
            "initial_config_hash": initial_snap.config_hash,
            "normal_reports": reports,
            "revocation_propagation": {
                "new_edition": next_edition,
                "new_config_hash": next_hash,
                "post_revoke_decision": post_revoke_report.audit_record.decision_status,
                "post_revoke_refusal_reason": post_revoke_report.audit_record.refusal_reason,
                "zero_breach_verified": post_revoke_report.audit_record.zero_breach_verified,
                "cache_before": pre_cache,
                "cache_after": post_cache,
            },
            "audit_count": len(service.list_audit_records(limit=50)),
        }

    if db_path is not None:
        return _execute(db_path)
    with tempfile.TemporaryDirectory(prefix="grid_rag_demo_") as tmp_dir:
        return _execute(Path(tmp_dir) / "demo_wal.db")


def run_degraded_scenario(
    db_path: Path | None = None,
    config_path: str | None = None,
) -> dict[str, Any]:
    """Run dirty, cross-region, revoked-only, future-clause, and overlap-conflict scenarios."""
    degraded_payload = json.loads(DEGRADED_SAMPLE_PATH.read_text(encoding="utf-8"))

    def _execute(active_db: Path) -> dict[str, Any]:
        service = _build_service(active_db, config_path=config_path, seed_path=NORMAL_SAMPLE_PATH)
        case_results: list[dict[str, Any]] = []
        for item in degraded_payload.get("degraded_cases", ()):
            req = CompliancePipelineRequest(
                session_id=str(item["case_id"]),
                dispatcher_id=str(item["dispatcher_id"]),
                dispatcher_region=str(item["dispatcher_region"]),
                dispatcher_tier=str(item["dispatcher_tier"]),
                operation_at=str(item["operation_at"]),
                turns=tuple(str(t) for t in item["turns"]),
            )
            report = service.execute_compliance_query(req)
            case_results.append(
                {
                    "case_id": item["case_id"],
                    "expected_outcome": item["expected_outcome"],
                    "decision_status": report.audit_record.decision_status,
                    "refusal_reason": report.audit_record.refusal_reason,
                    "cited_clause_ids": list(report.audit_record.cited_clause_ids),
                    "dropped_revoked_count": report.audit_record.dropped_revoked_count,
                    "unauthorized_blocked_count": report.audit_record.unauthorized_blocked_count,
                    "zero_breach_verified": report.audit_record.zero_breach_verified,
                    "answer_text": report.grounded_answer["answer_text"],
                }
            )

        overlap_blocked = False
        overlap_error = ""
        conflict_raw = degraded_payload.get("conflict_revision_attempt")
        if isinstance(conflict_raw, dict):
            try:
                service.protocol_store.commit_revision(
                    ProtocolRevision.from_dict(conflict_raw), expected_version=0
                )
            except EffectivePeriodOverlapError as exc:
                overlap_blocked = True
                overlap_error = str(exc)

        return {
            "mode": "degraded",
            "cases": case_results,
            "overlap_conflict_guard": {
                "blocked": overlap_blocked,
                "error": overlap_error,
            },
            "all_zero_breach": all(c["zero_breach_verified"] for c in case_results),
        }

    if db_path is not None:
        return _execute(db_path)
    with tempfile.TemporaryDirectory(prefix="grid_rag_degraded_") as tmp_dir:
        return _execute(Path(tmp_dir) / "degraded_wal.db")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="grid-rag-sentinel",
        description="Power grid dispatch protocol conversational RAG compliance CLI.",
    )
    parser.add_argument("--config", default=None, help="Path to JSON runtime config file.")
    parser.add_argument("--db", default=None, help="Path to SQLite WAL database file.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("demo", help="Run normal multi-turn dispatch and revocation propagation demo.")
    subparsers.add_parser("degraded", help="Run degraded, cross-region, revoked, and conflict scenarios.")

    q_parser = subparsers.add_parser("query", help="Execute a compliance-verified multi-turn query.")
    q_parser.add_argument("--session-id", default="CLI-SESSION-01")
    q_parser.add_argument("--dispatcher-id", required=True)
    q_parser.add_argument("--region", required=True, help="Dispatcher region code (e.g. CN-EC-JS).")
    q_parser.add_argument("--tier", required=True, help="Clearance tier (NATIONAL/REGIONAL/PROVINCIAL/PREFECTURAL).")
    q_parser.add_argument("--operation-at", required=True, help="ISO-8601 operational timestamp.")
    q_parser.add_argument("--turn", action="append", required=True, help="Dispatcher dialogue turn (repeatable).")
    q_parser.add_argument("--top-k", type=int, default=5)
    q_parser.add_argument("--seed", default=str(NORMAL_SAMPLE_PATH), help="Optional dataset JSON to seed if empty.")
    q_parser.add_argument("--export-json", default=None, help="Optional path for atomic compliance JSON export.")

    r_parser = subparsers.add_parser("revoke-protocol", help="Revoke an active protocol revision via WAL.")
    r_parser.add_argument("--clause-id", required=True)
    r_parser.add_argument("--revision-id", required=True)
    r_parser.add_argument("--expected-version", type=int, required=True)
    r_parser.add_argument("--revoked-at", required=True)
    r_parser.add_argument("--superseded-by", default=None)
    r_parser.add_argument("--reason", default="")
    r_parser.add_argument("--seed", default=None, help="Optional dataset JSON to seed before revocation.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    db_path = Path(args.db) if args.db else None

    if args.command == "demo":
        output = run_demo_scenario(db_path=db_path, config_path=args.config)
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    if args.command == "degraded":
        output = run_degraded_scenario(db_path=db_path, config_path=args.config)
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    if args.command == "query":
        seed = Path(args.seed) if args.seed else None
        if db_path is not None:
            service = _build_service(db_path, config_path=args.config, seed_path=seed)
            req = CompliancePipelineRequest(
                session_id=args.session_id,
                dispatcher_id=args.dispatcher_id,
                dispatcher_region=args.region,
                dispatcher_tier=args.tier,
                operation_at=args.operation_at,
                turns=tuple(args.turn),
                top_k=args.top_k,
            )
            report = service.execute_compliance_query(req, export_path=args.export_json)
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            return 0
        with tempfile.TemporaryDirectory(prefix="grid_rag_query_") as tmp_dir:
            service = _build_service(Path(tmp_dir) / "query.db", config_path=args.config, seed_path=seed)
            req = CompliancePipelineRequest(
                session_id=args.session_id,
                dispatcher_id=args.dispatcher_id,
                dispatcher_region=args.region,
                dispatcher_tier=args.tier,
                operation_at=args.operation_at,
                turns=tuple(args.turn),
                top_k=args.top_k,
            )
            report = service.execute_compliance_query(req, export_path=args.export_json)
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
            return 0

    if args.command == "revoke-protocol":
        if db_path is None:
            print(json.dumps({"error": "--db is required for revoke-protocol"}, ensure_ascii=False))
            return 2
        seed = Path(args.seed) if args.seed else None
        service = _build_service(db_path, config_path=args.config, seed_path=seed)
        try:
            rev, edition, config_hash = service.protocol_store.revoke_revision(
                clause_id=args.clause_id,
                revision_id=args.revision_id,
                expected_version=args.expected_version,
                revoked_at=args.revoked_at,
                superseded_by=args.superseded_by,
                reason=args.reason,
            )
        except (OptimisticLockError, ProtocolValidationError) as exc:
            print(json.dumps({"error": str(exc), "error_type": type(exc).__name__}, ensure_ascii=False))
            return 1
        print(
            json.dumps(
                {
                    "status": "REVOKED",
                    "revision": rev.to_dict(),
                    "edition": edition,
                    "config_hash": config_hash,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
