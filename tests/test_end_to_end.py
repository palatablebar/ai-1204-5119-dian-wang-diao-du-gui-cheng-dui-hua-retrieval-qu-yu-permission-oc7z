"""End-to-end integration tests covering CLI, HTTP server, WAL propagation, and anti-naive proofs."""

from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from grid_rag_sentinel import cli
from grid_rag_sentinel.core import ProtocolWalDatabase
from grid_rag_sentinel.grid_compliance_log import (
    CompliancePipelineRequest,
    GridComplianceLogService,
)
from grid_rag_sentinel.protocol_chain_store import RegionalAclRule
from grid_rag_sentinel.server import create_server

SAMPLE_DATASET = Path(__file__).resolve().parents[1] / "sample_data" / "grid_protocols_normal.json"


def _http_json(
    url: str, method: str = "GET", payload: dict | None = None
) -> tuple[int, dict]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestEndToEndGridRagSentinel(unittest.TestCase):
    """End-to-end tests for CLI commands, ThreadingHTTPServer, WAL propagation, and invariants."""

    def test_cli_demo_returns_valid_json_with_revocation_propagation(self) -> None:
        """CLI demo executes normal queries, revokes active clause, invalidates cache, and refuses."""
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["demo"])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["mode"], "demo")
        self.assertEqual(data["wal_journal_mode"], "wal")
        self.assertEqual(len(data["normal_reports"]), 2)
        self.assertEqual(
            data["normal_reports"][0]["audit_record"]["decision_status"],
            "ANSWERED_GROUNDED",
        )
        prop = data["revocation_propagation"]
        self.assertGreater(prop["new_edition"], data["initial_edition"])
        self.assertNotEqual(prop["new_config_hash"], data["initial_config_hash"])
        self.assertTrue(prop["zero_breach_verified"])
        self.assertGreaterEqual(prop["cache_after"]["cache_invalidations"], 1)

    def test_cli_degraded_blocks_cross_region_revoked_future_and_overlap(self) -> None:
        """CLI degraded validates all dirty/cross-region/revoked/future/overlap cases with zero breach."""
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["degraded"])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["mode"], "degraded")
        self.assertTrue(data["all_zero_breach"])
        self.assertTrue(data["overlap_conflict_guard"]["blocked"])

        by_id = {c["case_id"]: c for c in data["cases"]}
        self.assertEqual(by_id["DEG-CROSS-REGION-DENY"]["decision_status"], "REFUSED")
        self.assertEqual(by_id["DEG-EMPTY-QUERY"]["decision_status"], "REFUSED")
        # DEG-FUTURE-UNACTIVE must block the 2027 clause GD-EC-JS-500-03 and never cite it.
        self.assertGreaterEqual(by_id["DEG-FUTURE-UNACTIVE"]["dropped_revoked_count"], 1)
        self.assertNotIn("GD-EC-JS-500-03", by_id["DEG-FUTURE-UNACTIVE"]["cited_clause_ids"])
        self.assertNotIn("姿态传感器", by_id["DEG-FUTURE-UNACTIVE"]["answer_text"])
        # DEG-REVOKED-ONLY must NEVER cite REV-2024-01; it either cites active REV-2026-02 or refuses.
        self.assertGreaterEqual(by_id["DEG-REVOKED-ONLY"]["dropped_revoked_count"], 1)
        self.assertNotIn("口头回报", by_id["DEG-REVOKED-ONLY"]["answer_text"])

    def test_cli_query_and_revoke_protocol_against_persistent_wal_db(self) -> None:
        """CLI query + revoke-protocol + re-query propagates WAL state across invocations."""
        with tempfile.TemporaryDirectory(prefix="e2e_cli_") as tmp_dir:
            db_path = Path(tmp_dir) / "cli_wal.db"
            export_path = Path(tmp_dir) / "report.json"

            buf1 = io.StringIO()
            with redirect_stdout(buf1):
                rc1 = cli.main(
                    [
                        "--db",
                        str(db_path),
                        "query",
                        "--dispatcher-id",
                        "OP-SZ-019",
                        "--region",
                        "CN-EC-JS-SZ",
                        "--tier",
                        "PREFECTURAL",
                        "--operation-at",
                        "2026-10-15T10:00:00+08:00",
                        "--turn",
                        "车坊220kV变电站计划操作车梅2431线。",
                        "--turn",
                        "该线路合环倒负荷相角差限额是多少？",
                        "--export-json",
                        str(export_path),
                    ]
                )
            self.assertEqual(rc1, 0)
            rep1 = json.loads(buf1.getvalue())
            self.assertEqual(rep1["audit_record"]["decision_status"], "ANSWERED_GROUNDED")
            self.assertTrue(export_path.is_file())

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli.main(
                    [
                        "--db",
                        str(db_path),
                        "revoke-protocol",
                        "--clause-id",
                        "GD-EC-JS-SZ-220-01",
                        "--revision-id",
                        "REV-2026-01",
                        "--expected-version",
                        "1",
                        "--revoked-at",
                        "2026-10-15T09:00:00+08:00",
                    ]
                )
            self.assertEqual(rc2, 0)
            rev_out = json.loads(buf2.getvalue())
            self.assertEqual(rev_out["status"], "REVOKED")

            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = cli.main(
                    [
                        "--db",
                        str(db_path),
                        "query",
                        "--dispatcher-id",
                        "OP-SZ-019",
                        "--region",
                        "CN-EC-JS-SZ",
                        "--tier",
                        "PREFECTURAL",
                        "--operation-at",
                        "2026-10-15T10:00:00+08:00",
                        "--turn",
                        "车坊220kV变电站车梅2431线合环倒负荷相角差限额",
                    ]
                )
            self.assertEqual(rc3, 0)
            rep3 = json.loads(buf3.getvalue())
            self.assertEqual(rep3["audit_record"]["decision_status"], "REFUSED")
            self.assertEqual(
                rep3["audit_record"]["refusal_reason"],
                "REFUSED_ALL_CLAUSES_REVOKED_OR_INACTIVE",
            )

    def test_http_server_healthz_routes_query_revoke_and_conflict_409(self) -> None:
        """ThreadingHTTPServer on ephemeral port 0 serves healthz, routes, M1..M7, and 409 conflicts."""
        os.environ["GRID_RAG_QUIET_HTTP"] = "1"
        with tempfile.TemporaryDirectory(prefix="e2e_http_") as tmp_dir:
            server = create_server(
                host="127.0.0.1",
                port=0,
                db_path=Path(tmp_dir) / "http_wal.db",
                seed_path=SAMPLE_DATASET,
                export_dir=Path(tmp_dir) / "http_exports",
            )
            port = server.server_address[1]
            base = f"http://127.0.0.1:{port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                st, health = _http_json(f"{base}/healthz")
                self.assertEqual(st, 200)
                self.assertEqual(health["wal_journal_mode"], "wal")
                init_edition = health["edition"]

                st, routes = _http_json(f"{base}/routes")
                self.assertEqual(st, 200)
                route_paths = {r["path"] for r in routes["routes"]}
                self.assertIn("/api/compliance/query", route_paths)
                self.assertIn("/api/protocols/revoke", route_paths)

                # M1 endpoint check
                st, parsed = _http_json(
                    f"{base}/api/turns/parse",
                    method="POST",
                    payload={
                        "session_id": "HTTP-PARSE-1",
                        "turns": ["梅里500kV变电站Ⅰ母", "该站上述母线验电步骤"],
                    },
                )
                self.assertEqual(st, 200)
                self.assertIn("梅里变电站", parsed["substations"])

                # Full M1..M7 compliance query
                st, rep = _http_json(
                    f"{base}/api/compliance/query",
                    method="POST",
                    payload={
                        "session_id": "HTTP-Q-1",
                        "dispatcher_id": "OP-JS-042",
                        "dispatcher_region": "CN-EC-JS",
                        "dispatcher_tier": "PROVINCIAL",
                        "operation_at": "2026-10-15T09:30:00+08:00",
                        "turns": [
                            "梅里500kV变电站Ⅰ母冷备用转检修。",
                            "该站上述母线合接地刀闸前需断开哪些空开和压板？",
                        ],
                        "export_json": True,
                    },
                )
                self.assertEqual(st, 200)
                self.assertEqual(rep["audit_record"]["decision_status"], "ANSWERED_GROUNDED")
                self.assertTrue(rep["audit_record"]["zero_breach_verified"])

                # Stale version revocation must return HTTP 409 Conflict.
                st, err = _http_json(
                    f"{base}/api/protocols/revoke",
                    method="POST",
                    payload={
                        "clause_id": "GD-EC-JS-500-01",
                        "revision_id": "REV-2026-02",
                        "expected_version": 999,
                        "revoked_at": "2026-10-15T09:00:00+08:00",
                    },
                )
                self.assertEqual(st, 409)
                self.assertEqual(err["error_type"], "OptimisticLockError")

                # Valid revocation advances edition and invalidates retrieval cache.
                st, rev_ok = _http_json(
                    f"{base}/api/protocols/revoke",
                    method="POST",
                    payload={
                        "clause_id": "GD-EC-JS-500-01",
                        "revision_id": "REV-2026-02",
                        "expected_version": 2,
                        "revoked_at": "2026-10-15T09:00:00+08:00",
                    },
                )
                self.assertEqual(st, 200)
                self.assertGreater(rev_ok["edition"], init_edition)

                st, audits = _http_json(f"{base}/api/compliance/audits?limit=10")
                self.assertEqual(st, 200)
                self.assertGreaterEqual(len(audits["audits"]), 1)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    def test_wal_state_propagation_across_m3_m2_m4_m5_m6_m7(self) -> None:
        """ACL tightening in M3 propagates edition/hash to M2, invalidates M4 cache, and blocks query."""
        with tempfile.TemporaryDirectory(prefix="e2e_prop_") as tmp_dir:
            db = ProtocolWalDatabase(Path(tmp_dir) / "prop.db")
            svc = GridComplianceLogService(db=db)
            svc.protocol_store.seed_from_dataset(SAMPLE_DATASET)

            req = CompliancePipelineRequest(
                session_id="PROP-01",
                dispatcher_id="OP-EC-007",
                dispatcher_region="CN-EC",
                dispatcher_tier="REGIONAL",
                operation_at="2026-10-15T10:00:00+08:00",
                turns=("梅里500kV变电站2号主变中性点接地刀闸操作步骤",),
            )
            r1 = svc.execute_compliance_query(req)
            self.assertEqual(r1.audit_record.decision_status, "ANSWERED_GROUNDED")
            self.assertIn("GD-EC-JS-500-02", r1.audit_record.cited_clause_ids)

            # Tighten CN-EC-JS ACL to deny CN-EC regional access.
            svc.protocol_store.commit_acl_rule(
                RegionalAclRule(
                    rule_id="ACL-EC-JS-01",
                    region_code="CN-EC-JS",
                    min_tier="PROVINCIAL",
                    allowed_prefixes=("CN-EC-JS",),
                    denied_regions=("CN-EC-ZJ", "CN-NC", "CN-EC"),
                    restricted_tags=("220kv_bus_transfer",),
                    version=1,
                ),
                expected_version=1,
            )

            r2 = svc.execute_compliance_query(req)
            self.assertEqual(r2.audit_record.decision_status, "REFUSED")
            self.assertGreater(r2.audit_record.edition, r1.audit_record.edition)
            self.assertNotEqual(r2.audit_record.config_hash, r1.audit_record.config_hash)
            self.assertTrue(r2.audit_record.zero_breach_verified)
            self.assertGreaterEqual(svc.rag_fetch.get_cache_stats().cache_invalidations, 1)

    def test_anti_naive_counterexample_pre_filter_vs_post_filter_idf_isolation(self) -> None:
        """Anti-naive proof: unauthorized out-of-region clauses never enter M4 BM25 pool or leak."""
        with tempfile.TemporaryDirectory(prefix="e2e_anti_naive_") as tmp_dir:
            db = ProtocolWalDatabase(Path(tmp_dir) / "anti.db")
            svc = GridComplianceLogService(db=db)
            svc.protocol_store.seed_from_dataset(SAMPLE_DATASET)

            # A naive post-filter RAG retrieves global top-1 (GD-NAT-BLACKSTART-01) and either leaks it
            # or falls back. Our pre-filter pipeline prunes it in M2 so authorized_pool_size excludes it.
            req = CompliancePipelineRequest(
                session_id="ANTI-NAIVE-01",
                dispatcher_id="OP-SZ-019",
                dispatcher_region="CN-EC-JS-SZ",
                dispatcher_tier="PREFECTURAL",
                operation_at="2026-10-15T10:00:00+08:00",
                turns=("特高压直流双极闭锁后一级抽水蓄能黑启动电源充电500kV骨干网架步骤",),
            )
            report = svc.execute_compliance_query(req)
            self.assertEqual(report.clearance_summary["authorized_count"], 1)
            self.assertEqual(report.retrieval_summary["authorized_pool_size"], 1)
            self.assertEqual(report.retrieval_summary["hit_count"], 0)
            self.assertEqual(report.audit_record.decision_status, "REFUSED")
            self.assertTrue(report.audit_record.zero_breach_verified)

    def test_anti_naive_counterexample_obsolete_clause_scores_higher_lexically_but_is_dropped(self) -> None:
        """Anti-naive proof: even when user repeats exact revoked wording ('口头回报'), M5 blocks it."""
        with tempfile.TemporaryDirectory(prefix="e2e_obsolete_") as tmp_dir:
            db = ProtocolWalDatabase(Path(tmp_dir) / "obsolete.db")
            svc = GridComplianceLogService(db=db)
            svc.protocol_store.seed_from_dataset(SAMPLE_DATASET)

            req = CompliancePipelineRequest(
                session_id="ANTI-NAIVE-02",
                dispatcher_id="OP-JS-042",
                dispatcher_region="CN-EC-JS",
                dispatcher_tier="PROVINCIAL",
                operation_at="2026-10-15T10:00:00+08:00",
                turns=(
                    "梅里500kV变电站Ⅰ母由冷备用转检修时，是否允许直接合上接地刀闸并口头回报省调？",
                ),
            )
            report = svc.execute_compliance_query(req)
            self.assertTrue(report.audit_record.zero_breach_verified)
            self.assertGreaterEqual(report.audit_record.dropped_revoked_count, 1)
            self.assertNotIn("REV-2024-01", report.grounded_answer["cited_revision_ids"])
            self.assertNotIn("口头回报", report.grounded_answer["answer_text"])
            self.assertIn("苏电调规〔2026〕09号", report.grounded_answer["answer_text"])

    def test_all_cited_sentences_across_mixed_dispatchers_satisfy_verbatim_and_zero_breach(self) -> None:
        """Invariant test: across national/regional/provincial/prefectural dispatchers, zero breaches occur."""
        with tempfile.TemporaryDirectory(prefix="e2e_inv_") as tmp_dir:
            db = ProtocolWalDatabase(Path(tmp_dir) / "inv.db")
            svc = GridComplianceLogService(db=db)
            svc.protocol_store.seed_from_dataset(SAMPLE_DATASET)

            scenarios = [
                ("OP-NAT-1", "CN", "NATIONAL", ("特高压直流双极闭锁黑启动电源恢复规程",)),
                ("OP-EC-1", "CN-EC", "REGIONAL", ("东善桥500kV变电站苏沪联络线同期并列频差要求",)),
                ("OP-NC-1", "CN-NC", "REGIONAL", ("房山500kV变电站京津冀环网解列重合闸操作",)),
                ("OP-ZJ-1", "CN-EC-ZJ", "PROVINCIAL", ("瓶窑500kV变电站Ⅱ母母联断路器冷倒操作",)),
                ("OP-SZ-1", "CN-EC-JS-SZ", "PREFECTURAL", ("车坊220kV变电站车梅2431线合环电压差限额",)),
            ]
            for idx, (op_id, region, tier, turns) in enumerate(scenarios):
                report = svc.execute_compliance_query(
                    CompliancePipelineRequest(
                        session_id=f"INV-{idx}",
                        dispatcher_id=op_id,
                        dispatcher_region=region,
                        dispatcher_tier=tier,
                        operation_at="2026-10-15T10:00:00+08:00",
                        turns=turns,
                    )
                )
                self.assertEqual(report.audit_record.decision_status, "ANSWERED_GROUNDED")
                self.assertTrue(report.audit_record.zero_breach_verified)
                self.assertTrue(report.grounded_answer["all_spans_verbatim_verified"])


if __name__ == "__main__":
    unittest.main()
