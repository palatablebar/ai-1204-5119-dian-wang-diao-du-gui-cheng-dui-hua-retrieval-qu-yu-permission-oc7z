"""Tests for switch-aware station↔voltage binding and station-less umbrella recall.

Covers the delivery invariants from the station-voltage guard task:

* multi-turn station history is retained per station instead of collapsed to the last item;
* switching substations releases the old station voltage and rebinds the active station;
* a single multi-station inquiry keeps independent station→voltage correspondences;
* same-station voltage contradictions are blocked/down-ranked and never lead;
* station-agnostic grid/province governing clauses are never killed for lacking a name;
* the behaviour is reachable through the existing HTTP Q&A entry and CLI pipeline.
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from grid_rag_sentinel import cli
from grid_rag_sentinel.core import ProtocolWalDatabase
from grid_rag_sentinel.dispatch_turn_parser import (
    DispatchTurnParserService,
    ParseTurnRequest,
)
from grid_rag_sentinel.grid_compliance_log import (
    CompliancePipelineRequest,
    GridComplianceLogService,
)
from grid_rag_sentinel.protocol_chain_store import ProtocolChainStoreService
from grid_rag_sentinel.region_clearance_gate import (
    ClearancePrincipal,
    RegionClearanceGateService,
)
from grid_rag_sentinel.server import create_server
from grid_rag_sentinel.substation_rag_fetch import SubstationRagFetchService

PROJECT_ROOT = Path(__file__).resolve().parents[1]
GUARD_DATASET = PROJECT_ROOT / "sample_data" / "grid_station_voltage_guard.json"
NORMAL_DATASET = PROJECT_ROOT / "sample_data" / "grid_protocols_normal.json"

SWITCH_TURNS = [
    "梅里500kV变电站Ⅰ母冷备用转检修，需要先了解保护压板和二次空开的操作要求。",
    "现在切换到车坊220kV变电站，车梅2431线准备合环倒负荷。",
    "该线路合环倒负荷时对电压差和相角差有哪些限额要求？",
]

MISMATCH_QUERY = [
    "梅里500kV变电站Ⅰ母冷备用转检修合接地刀闸前，需要退出哪些保护压板、"
    "断开哪些电压互感器二次空开？"
]

MULTI_STATION_TURNS = [
    "梅里500kV变电站和车坊220kV变电站分别倒闸：梅里500kV变电站合接地刀闸前的"
    "压板和二次空开要求，以及车坊220kV变电站车梅2431线合环的电压差相角差限额"
    "分别是什么？"
]


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestStationVoltageBindingResolution(unittest.TestCase):
    """M1: per-station ledger, switch invalidation, and multi-station separation."""

    def setUp(self) -> None:
        self.svc = DispatchTurnParserService()

    def test_station_switch_releases_old_station_voltage(self) -> None:
        resolved = self.svc.parse_turns("GUARD-M1-SWITCH", SWITCH_TURNS)

        self.assertEqual(resolved.substations, ("车坊变电站",))
        self.assertEqual(resolved.voltage_levels_kv, (220,))
        self.assertEqual(
            resolved.active_station_voltage_map(), {"车坊变电站": 220}
        )

        active = [(b.station, b.voltage_kv) for b in resolved.station_voltage_bindings]
        self.assertEqual(active, [("车坊变电站", 220)])

        ledger = {b.station: (b.voltage_kv, b.active) for b in resolved.station_ledger}
        self.assertEqual(ledger["梅里变电站"], (500, False))
        self.assertEqual(ledger["车坊变电站"], (220, True))

        self.assertTrue(
            any(w.startswith("STALE_STATION_VOLTAGE_RELEASED:梅里变电站:500kV") for w in resolved.warnings)
        )
        # The stale 500kV voltage and old station name must not be rewritten into retrieval.
        self.assertNotIn("500kV", resolved.rewritten_query)
        self.assertNotIn("梅里", resolved.rewritten_query)

        # Character offsets remain verifiable after the ledger rework.
        request = ParseTurnRequest.from_raw_turns("GUARD-M1-SWITCH", SWITCH_TURNS)
        self.assertTrue(self.svc.verify_entity_offsets(request, resolved))

    def test_multi_station_in_current_turn_keeps_separate_pairs(self) -> None:
        resolved = self.svc.parse_turns("GUARD-M1-MULTI", MULTI_STATION_TURNS)

        self.assertEqual(
            resolved.active_station_voltage_map(),
            {"梅里变电站": 500, "车坊变电站": 220},
        )
        pairs = [(b.station, b.voltage_kv) for b in resolved.station_voltage_bindings]
        self.assertIn(("梅里变电站", 500), pairs)
        self.assertIn(("车坊变电站", 220), pairs)
        self.assertEqual(len(resolved.station_voltage_bindings), 2)
        self.assertTrue(
            any("MULTI_STATION_VOLTAGE_BINDINGS_PRESERVED" in w for w in resolved.warnings)
        )

    def test_switch_and_discourse_prefixes_are_canonicalized_to_place_names(self) -> None:
        switched = self.svc.parse_turns(
            "GUARD-M1-CLEAN-1", ["现在切换到车坊220kV变电站车梅2431线准备合环。"]
        )
        self.assertEqual(switched.substations, ("车坊变电站",))
        self.assertEqual(switched.voltage_levels_kv, (220,))

        asked_first = self.svc.parse_turns(
            "GUARD-M1-CLEAN-2", ["先问梅里500kV变电站Ⅰ母冷备用转检修要求。"]
        )
        self.assertEqual(asked_first.substations, ("梅里变电站",))
        self.assertEqual(asked_first.voltage_levels_kv, (500,))

        conjunctive = self.svc.parse_turns(
            "GUARD-M1-CLEAN-3",
            ["梅里500kV变电站和车坊220kV变电站分别操作，以及车坊220kV变电站二次核对。"],
        )
        self.assertEqual(
            set(conjunctive.active_station_voltage_map()), {"梅里变电站", "车坊变电站"}
        )

    def test_elliptical_multi_station_enumeration_inherits_each_station_voltage(self) -> None:
        """Last turn references known stations by place core without the suffix.

        e.g. "梅里和车坊这两个站" must re-activate both ledger stations and inherit
        each station's own voltage rather than collapsing to the most recent station.
        """
        resolved = self.svc.parse_turns(
            "GUARD-M1-ELLIPTICAL",
            [
                "梅里500kV变电站Ⅰ母冷备用转检修。",
                "车坊220kV变电站车梅2431线合环倒负荷。",
                "梅里和车坊这两个站分别操作时，压板空开与电压差相角差要求是什么？",
            ],
        )
        self.assertEqual(
            resolved.active_station_voltage_map(),
            {"梅里变电站": 500, "车坊变电站": 220},
        )
        bases = {b.station: b.basis for b in resolved.station_voltage_bindings}
        self.assertEqual(bases["梅里变电站"], "station_history")
        self.assertEqual(bases["车坊变电站"], "station_history")

    def test_original_coreference_scenarios_still_bind_their_station_voltage(self) -> None:
        resolved = self.svc.parse_turns(
            "GUARD-M1-REG-1",
            [
                "准备对梅里５００ｋＶ变电站Ⅰ母开展停电倒闸，当前处于冷备用状态。",
                "该站上述母线转检修合接地刀闸前需要做哪些保护压板和二次空开操作？",
            ],
        )
        self.assertIn("梅里变电站", resolved.substations)
        self.assertIn(500, resolved.voltage_levels_kv)
        self.assertEqual(resolved.active_station_voltage_map().get("梅里变电站"), 500)
        self.assertEqual(len(resolved.coref_links), 2)


class TestVoltageContextGuardRetrieval(unittest.TestCase):
    """M4: mismatch blocking/down-ranking and umbrella fair recall."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_guard_m4_")
        self.db = ProtocolWalDatabase(Path(self._tmp.name) / "guard_m4.db")
        self.protocol_store = ProtocolChainStoreService(db=self.db)
        self.snapshot = self.protocol_store.seed_from_dataset(GUARD_DATASET)
        self.parser = DispatchTurnParserService()
        self.gate = RegionClearanceGateService()
        self.principal_js = ClearancePrincipal("OP-JS-042", "CN-EC-JS", "PROVINCIAL")
        self.pruned_js = self.gate.prune_for_dispatcher(self.principal_js, self.snapshot)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _retrieve(self, turns, service: SubstationRagFetchService | None = None, top_k: int = 5):
        query = self.parser.parse_turns("GUARD-M4", turns)
        retriever = service or SubstationRagFetchService()
        return query, retriever.retrieve(query, self.pruned_js, top_k=top_k)

    def test_same_station_voltage_mismatch_blocked_and_correct_clause_leads(self) -> None:
        _, result = self._retrieve(MISMATCH_QUERY)

        self.assertEqual(result.status, "OK")
        hit_ids = [h.revision.clause_id for h in result.hits]
        self.assertEqual(hit_ids[0], "GD-GUARD-MEILI-500-01")
        self.assertIn("GD-GUARD-JS-GOV-01", hit_ids)
        self.assertNotIn("GD-GUARD-MEILI-220-01", hit_ids)

        suppressed_ids = [h.revision.clause_id for h in result.suppressed_hits]
        self.assertIn("GD-GUARD-MEILI-220-01", suppressed_ids)
        guard = result.diagnostics["voltage_guard"]
        self.assertEqual(guard["policy"], "block")
        self.assertGreaterEqual(guard["blocked_count"], 1)
        blocked_record = next(
            item for item in guard["blocked"] if item["clause_id"] == "GD-GUARD-MEILI-220-01"
        )
        self.assertEqual(blocked_record["query_voltage_kv"], 500)
        self.assertEqual(blocked_record["clause_voltage_kv"], 220)

        by_id = {h.revision.clause_id: h for h in result.hits}
        self.assertEqual(
            by_id["GD-GUARD-MEILI-500-01"].context_status, "STATION_VOLTAGE_MATCH"
        )
        self.assertEqual(
            by_id["GD-GUARD-JS-GOV-01"].context_status, "STATION_AGNOSTIC_GOVERNANCE"
        )
        self.assertEqual(by_id["GD-GUARD-JS-GOV-01"].context_tier, 0)

    def test_switch_query_ranks_new_station_clause_first_and_guards_new_station_baits(self) -> None:
        query, result = self._retrieve(SWITCH_TURNS)

        self.assertEqual(query.active_station_voltage_map(), {"车坊变电站": 220})
        self.assertEqual(result.hits[0].revision.clause_id, "GD-GUARD-CHEFANG-220-01")
        hit_ids = [h.revision.clause_id for h in result.hits]
        self.assertNotIn("GD-GUARD-MEILI-500-01", hit_ids)
        suppressed_ids = [h.revision.clause_id for h in result.suppressed_hits]
        self.assertIn("GD-GUARD-CHEFANG-110-01", suppressed_ids)
        # The station-less provincial umbrella stays visible after the switch.
        self.assertIn("GD-GUARD-JS-GOV-01", hit_ids)

    def test_multi_station_retrieval_covers_each_station_and_blocks_all_voltage_baits(self) -> None:
        _, result = self._retrieve(MULTI_STATION_TURNS)

        hit_ids = {h.revision.clause_id for h in result.hits}
        self.assertIn("GD-GUARD-MEILI-500-01", hit_ids)
        self.assertIn("GD-GUARD-CHEFANG-220-01", hit_ids)
        for hit in result.hits:
            self.assertNotEqual(hit.context_status, "SAME_STATION_VOLTAGE_MISMATCH")

        suppressed_ids = {h.revision.clause_id for h in result.suppressed_hits}
        self.assertIn("GD-GUARD-MEILI-220-01", suppressed_ids)
        self.assertIn("GD-GUARD-CHEFANG-110-01", suppressed_ids)

    def test_downrank_policy_keeps_mismatch_but_orders_it_after_matches(self) -> None:
        downrank_svc = SubstationRagFetchService({"voltage_mismatch_policy": "downrank"})
        _, result = self._retrieve(MISMATCH_QUERY, service=downrank_svc)

        ids = [h.revision.clause_id for h in result.hits]
        self.assertEqual(ids[0], "GD-GUARD-MEILI-500-01")
        mismatch = next(h for h in result.hits if h.revision.clause_id == "GD-GUARD-MEILI-220-01")
        self.assertEqual(mismatch.context_status, "SAME_STATION_VOLTAGE_MISMATCH")
        self.assertEqual(mismatch.context_tier, 1)
        self.assertGreater(ids.index("GD-GUARD-MEILI-220-01"), ids.index("GD-GUARD-MEILI-500-01"))

    def test_guard_off_restores_broad_fusion_without_hard_exclusion(self) -> None:
        relaxed = SubstationRagFetchService(
            {"voltage_mismatch_policy": "off", "context_rerank": False}
        )
        _, result = self._retrieve(MISMATCH_QUERY, service=relaxed)
        ids = [h.revision.clause_id for h in result.hits]
        # With the guard disabled the contradictory same-station clause is retained and
        # naive RRF can even let the near-identical bait lead — the exact ranking
        # distortion the default block/rerank policy prevents.
        self.assertIn("GD-GUARD-MEILI-220-01", ids)
        self.assertEqual(result.suppressed_hits, ())
        mismatch = next(h for h in result.hits if h.revision.clause_id == "GD-GUARD-MEILI-220-01")
        self.assertEqual(mismatch.context_status, "SAME_STATION_VOLTAGE_MISMATCH")


class TestGuardThroughCompliancePipelineAndHttpEntry(unittest.TestCase):
    """M1-M7 pipeline and the existing HTTP Q&A entry must deliver the guard behaviour."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_guard_e2e_")
        self.db = ProtocolWalDatabase(Path(self._tmp.name) / "guard_e2e.db")
        self.service = GridComplianceLogService(db=self.db)
        self.service.protocol_store.seed_from_dataset(GUARD_DATASET)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, scenario: dict) -> object:
        return self.service.execute_compliance_query(CompliancePipelineRequest.from_dict(scenario))

    def test_guard_fixture_scenarios_all_satisfy_declared_invariants(self) -> None:
        payload = json.loads(GUARD_DATASET.read_text(encoding="utf-8"))
        for scenario in payload["guard_scenarios"]:
            report = self._run(scenario)
            expect = scenario.get("expect") or {}
            self.assertEqual(
                report.audit_record.decision_status,
                expect.get("decision", "ANSWERED_GROUNDED"),
                msg=scenario["case_id"],
            )
            cited = report.audit_record.cited_clause_ids
            for clause_id in expect.get("must_cite", ()):
                self.assertIn(clause_id, cited, msg=f"{scenario['case_id']} cite {clause_id}")
            for clause_id in expect.get("must_not_cite", ()):
                self.assertNotIn(clause_id, cited, msg=f"{scenario['case_id']} forbidden cite {clause_id}")
            for fragment in expect.get("answer_contains", ()):
                self.assertIn(
                    fragment,
                    report.grounded_answer["answer_text"],
                    msg=f"{scenario['case_id']} answer fragment {fragment}",
                )
            self.assertTrue(report.audit_record.zero_breach_verified, msg=scenario["case_id"])

    def test_default_normal_seed_switch_conversation_is_guard_correct(self) -> None:
        db = ProtocolWalDatabase(Path(self._tmp.name) / "normal_default.db")
        service = GridComplianceLogService(db=db)
        service.protocol_store.seed_from_dataset(NORMAL_DATASET)
        report = service.execute_compliance_query(
            CompliancePipelineRequest(
                session_id="GUARD-DEFAULT-SEED",
                dispatcher_id="OP-JS-042",
                dispatcher_region="CN-EC-JS",
                dispatcher_tier="PROVINCIAL",
                operation_at="2026-10-15T09:30:00+08:00",
                turns=tuple(SWITCH_TURNS),
            )
        )
        self.assertEqual(report.audit_record.decision_status, "ANSWERED_GROUNDED")
        pq = report.parsed_query
        self.assertEqual(pq["station_voltage_map"], {"车坊变电站": 220})
        ledger = {row["station"]: row["voltage_kv"] for row in pq["station_ledger"]}
        self.assertEqual(ledger["梅里变电站"], 500)
        cited = report.audit_record.cited_clause_ids
        self.assertIn("GD-EC-JS-SZ-220-01", cited)
        self.assertIn("GD-EC-JS-GOV-UMBRELLA-01", cited)
        self.assertNotIn("GD-EC-JS-MEILI-220-01", cited)
        self.assertTrue(report.audit_record.zero_breach_verified)

    def test_http_turns_parse_and_compliance_query_expose_guard_context(self) -> None:
        import os

        os.environ["GRID_RAG_QUIET_HTTP"] = "1"
        export_dir = Path(self._tmp.name) / "exports"
        server = create_server(
            host="127.0.0.1",
            port=0,
            db_path=Path(self._tmp.name) / "guard_http.db",
            seed_path=GUARD_DATASET,
            export_dir=export_dir,
        )
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            status, parsed = _http_json(
                f"{base}/api/turns/parse",
                method="POST",
                payload={"session_id": "HTTP-GUARD-PARSE", "turns": SWITCH_TURNS},
            )
            self.assertEqual(status, 200)
            self.assertEqual(parsed["station_voltage_map"], {"车坊变电站": 220})
            ledger = {row["station"]: (row["voltage_kv"], row["active"]) for row in parsed["station_ledger"]}
            self.assertEqual(ledger["梅里变电站"], (500, False))

            status, report = _http_json(
                f"{base}/api/compliance/query",
                method="POST",
                payload={
                    "session_id": "HTTP-GUARD-Q2",
                    "dispatcher_id": "OP-JS-042",
                    "dispatcher_region": "CN-EC-JS",
                    "dispatcher_tier": "PROVINCIAL",
                    "operation_at": "2026-10-15T09:30:00+08:00",
                    "turns": MISMATCH_QUERY,
                },
            )
            self.assertEqual(status, 200)
            self.assertEqual(report["audit_record"]["decision_status"], "ANSWERED_GROUNDED")
            cited = report["audit_record"]["cited_clause_ids"]
            self.assertIn("GD-GUARD-MEILI-500-01", cited)
            self.assertIn("GD-GUARD-JS-GOV-01", cited)
            self.assertNotIn("GD-GUARD-MEILI-220-01", cited)
            suppressed = [h["clause_id"] for h in report["retrieval_summary"]["suppressed_hits"]]
            self.assertIn("GD-GUARD-MEILI-220-01", suppressed)
            self.assertTrue(report["audit_record"]["zero_breach_verified"])

            status, multi = _http_json(
                f"{base}/api/compliance/query",
                method="POST",
                payload={
                    "session_id": "HTTP-GUARD-Q3",
                    "dispatcher_id": "OP-JS-042",
                    "dispatcher_region": "CN-EC-JS",
                    "dispatcher_tier": "PROVINCIAL",
                    "operation_at": "2026-10-15T09:30:00+08:00",
                    "turns": MULTI_STATION_TURNS,
                },
            )
            self.assertEqual(status, 200)
            multi_cited = multi["audit_record"]["cited_clause_ids"]
            self.assertIn("GD-GUARD-MEILI-500-01", multi_cited)
            self.assertIn("GD-GUARD-CHEFANG-220-01", multi_cited)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_cli_guard_subcommand_reports_all_checks_passed(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["guard"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "station_voltage_guard")
        self.assertTrue(payload["all_checks_passed"])
        self.assertEqual(payload["scenario_count"], 5)
        for scenario in payload["scenarios"]:
            self.assertTrue(scenario["passed"], msg=scenario["case_id"])


if __name__ == "__main__":
    unittest.main()
