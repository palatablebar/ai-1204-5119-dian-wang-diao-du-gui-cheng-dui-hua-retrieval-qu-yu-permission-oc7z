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
GUARD_SAMPLE_PATH = PROJECT_ROOT / "sample_data" / "grid_station_voltage_guard.json"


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


def _evaluate_guard_expectations(scenario: dict[str, Any], report: Any) -> list[dict[str, Any]]:
    """Evaluate one guard scenario's declared invariants against a live pipeline report."""
    expect = scenario.get("expect") or {}
    checks: list[dict[str, Any]] = []

    def _check(name: str, passed: bool, detail: str = "") -> None:
        checks.append({"name": name, "passed": bool(passed), "detail": detail})

    decision = report.audit_record.decision_status
    if "decision" in expect:
        _check("decision", decision == expect["decision"], f"expected={expect['decision']} actual={decision}")

    parsed_map = dict(report.parsed_query.get("station_voltage_map") or {})
    for expected_binding in expect.get("active_bindings", ()) or ():
        station = str(expected_binding.get("station") or "")
        voltage = expected_binding.get("voltage_kv")
        actual = parsed_map.get(station)
        if voltage in (None, 0):
            passed = station in parsed_map
        else:
            passed = actual == int(voltage)
        _check(
            f"active_binding:{station}={voltage}kV",
            passed,
            f"station_voltage_map={parsed_map}",
        )

    for released in expect.get("not_in_active_map", ()) or ():
        station, _, voltage_text = str(released).partition(":")
        expected_voltage = int(voltage_text.replace("kV", "")) if voltage_text else None
        actual = parsed_map.get(station)
        passed = actual != expected_voltage
        _check(f"stale_binding_released:{released}", passed, f"station_voltage_map={parsed_map}")

    hits = report.retrieval_summary.get("hits", [])
    if expect.get("top_hit_clause"):
        top_clause = hits[0]["clause_id"] if hits else None
        _check(
            "top_hit_clause",
            top_clause == expect["top_hit_clause"],
            f"expected={expect['top_hit_clause']} actual={top_clause}",
        )

    cited = list(report.audit_record.cited_clause_ids)
    if expect.get("top_cited_clause"):
        top_cited = cited[0] if cited else None
        _check(
            "top_cited_clause",
            top_cited == expect["top_cited_clause"],
            f"expected={expect['top_cited_clause']} actual={top_cited}",
        )

    for clause_id in expect.get("must_cite", ()) or ():
        _check(f"must_cite:{clause_id}", clause_id in cited, f"cited={cited}")
    for clause_id in expect.get("must_not_cite", ()) or ():
        _check(f"must_not_cite:{clause_id}", clause_id not in cited, f"cited={cited}")

    prefix = expect.get("hit_order_prefix", ()) or ()
    if prefix:
        actual_prefix = [hit["clause_id"] for hit in hits[: len(prefix)]]
        _check("hit_order_prefix", actual_prefix == list(prefix), f"actual_prefix={actual_prefix}")

    answer_text = report.grounded_answer.get("answer_text", "") or ""
    for fragment in expect.get("answer_contains", ()) or ():
        _check(f"answer_contains:{fragment}", fragment in answer_text, "fragment missing from answer")

    return checks


def run_station_voltage_guard_scenario(
    db_path: Path | None = None,
    config_path: str | None = None,
    dataset_path: Path | None = None,
) -> dict[str, Any]:
    """Run the station-switch / per-station-voltage / umbrella-recall guard scenarios.

    Uses the same M1->M7 compliance entry as the HTTP ``/api/compliance/query`` route
    and the ``query`` CLI subcommand; it only adds expectation evaluation for delivery
    verification. ``dataset_path`` must contain both ``protocol_revisions`` and
    ``guard_scenarios``; defaults to the shipped guard fixture.
    """
    seed_path = Path(dataset_path) if dataset_path is not None else GUARD_SAMPLE_PATH
    guard_payload = json.loads(seed_path.read_text(encoding="utf-8"))

    def _execute(active_db: Path) -> dict[str, Any]:
        service = _build_service(active_db, config_path=config_path, seed_path=seed_path)
        scenario_results: list[dict[str, Any]] = []
        all_passed = True
        for scenario in guard_payload.get("guard_scenarios", ()):
            req = CompliancePipelineRequest.from_dict(scenario)
            report = service.execute_compliance_query(req)
            checks = _evaluate_guard_expectations(scenario, report)
            scenario_passed = all(check["passed"] for check in checks)
            all_passed = all_passed and scenario_passed
            scenario_results.append(
                {
                    "case_id": scenario.get("case_id"),
                    "session_id": scenario.get("session_id"),
                    "description": scenario.get("description"),
                    "passed": scenario_passed,
                    "decision_status": report.audit_record.decision_status,
                    "refusal_reason": report.audit_record.refusal_reason,
                    "station_voltage_map": report.parsed_query.get("station_voltage_map", {}),
                    "station_ledger": report.parsed_query.get("station_ledger", []),
                    "top_hits": [
                        {
                            "clause_id": hit["clause_id"],
                            "substation": hit["substation"],
                            "voltage_kv": hit["voltage_kv"],
                            "context_status": hit["context_status"],
                        }
                        for hit in report.retrieval_summary.get("hits", [])
                    ],
                    "suppressed_hits": [
                        {
                            "clause_id": hit["clause_id"],
                            "substation": hit["substation"],
                            "voltage_kv": hit["voltage_kv"],
                            "context_status": hit["context_status"],
                        }
                        for hit in report.retrieval_summary.get("suppressed_hits", [])
                    ],
                    "cited_clause_ids": list(report.audit_record.cited_clause_ids),
                    "checks": checks,
                }
            )
        cache_stats = service.rag_fetch.get_cache_stats().to_dict()
        return {
            "mode": "station_voltage_guard",
            "dataset_id": guard_payload.get("dataset_id"),
            "all_checks_passed": all_passed,
            "scenario_count": len(scenario_results),
            "scenarios": scenario_results,
            "cache_stats": cache_stats,
        }

    if db_path is not None:
        return _execute(db_path)
    with tempfile.TemporaryDirectory(prefix="grid_rag_guard_") as tmp_dir:
        return _execute(Path(tmp_dir) / "guard_wal.db")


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
    guard_parser = subparsers.add_parser(
        "guard",
        help="Verify station-switch voltage rebinding, per-station voltage retention, and umbrella recall.",
    )
    guard_parser.add_argument("--seed", default=str(GUARD_SAMPLE_PATH), help="Guard scenario dataset JSON.")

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

    if args.command == "guard":
        seed_path = Path(args.seed) if args.seed else GUARD_SAMPLE_PATH
        output = run_station_voltage_guard_scenario(
            db_path=db_path,
            config_path=args.config,
            dataset_path=seed_path if seed_path.is_file() else GUARD_SAMPLE_PATH,
        )
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0 if output["all_checks_passed"] else 1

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
