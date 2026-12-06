"""Unit tests for M1 dispatch_turn_parser (includes )."""

from __future__ import annotations

import unittest

from grid_rag_sentinel.dispatch_turn_parser import (
    DispatchTurnParserService,
    ParseTurnRequest,
)


class TestDispatchTurnParser(unittest.TestCase):
    """Tests for multi-turn coreference resolution and character-level offset integrity."""

    def setUp(self) -> None:
        self.svc = DispatchTurnParserService()

    def test_coreference_resolution_and_char_offset_integrity(self) -> None:
        """Full-width Unicode normalization and multi-turn coref preserve exact raw offsets."""
        raw_turns = [
            "计划对梅里５００ｋＶ变电站Ⅰ母执行冷备用转检修操作。",
            "该站上述母线合接地刀闸前是否需要断开电压互感器二次空开？",
        ]
        req = ParseTurnRequest.from_raw_turns("DISP-GUARD_45-01", raw_turns)
        resolved = self.svc.parse_request(req)

        self.assertIn("梅里变电站", resolved.substations)
        self.assertIn(500, resolved.voltage_levels_kv)
        self.assertTrue(any("Ⅰ母" in eq for eq in resolved.equipment_mentions))
        self.assertEqual(len(resolved.coref_links), 2)
        self.assertTrue(self.svc.verify_entity_offsets(req, resolved))

        # Check exact raw substring recovery on full-width characters.
        kv_spans = [sp for sp in resolved.entity_spans if sp.entity_type == "voltage_kv"]
        self.assertEqual(len(kv_spans), 1)
        self.assertEqual(kv_spans[0].canonical_value, "500kV")
        self.assertEqual(raw_turns[0][kv_spans[0].char_start : kv_spans[0].char_end], "５００ｋＶ")

        # Check pronoun spans slice raw_latest_turn verbatim.
        for link in resolved.coref_links:
            self.assertEqual(
                raw_turns[1][link.pronoun_char_start : link.pronoun_char_end],
                link.pronoun,
            )

    def test_transformer_and_line_coreference_carryover(self) -> None:
        """Follow-up referencing '上述主变' and '该线路' binds to prior turns."""
        resolved = self.svc.parse_turns(
            "DISP-M1-02",
            [
                "梅里500kV变电站2号主变停电倒闸，同时安排车梅2431线倒负荷。",
                "上述主变中性点接地刀闸和该线路合环顺序如何衔接？",
            ],
        )
        resolved_values = {link.resolved_value for link in resolved.coref_links}
        self.assertIn("2号主变", resolved_values)
        self.assertIn("车梅2431线", resolved_values)
        self.assertIn("梅里变电站", resolved.rewritten_query)
        self.assertIn("2号主变", resolved.rewritten_query)

    def test_single_turn_explicit_entities_no_spurious_coref(self) -> None:
        """Single explicit utterance extracts entities cleanly without emitting coref warnings."""
        resolved = self.svc.parse_turns(
            "DISP-M1-03",
            ["车坊220kV变电站执行车梅2431线合环倒负荷的相角差限额是多少？"],
        )
        self.assertEqual(resolved.turn_count, 1)
        self.assertIn("车坊变电站", resolved.substations)
        self.assertIn(220, resolved.voltage_levels_kv)
        self.assertIn("车梅2431线", resolved.equipment_mentions)
        self.assertEqual(len(resolved.coref_links), 0)
        self.assertFalse(resolved.is_empty_intent)

    def test_unresolved_pronoun_emits_warning_without_crashing(self) -> None:
        """Pronoun with no antecedent in conversation history records an explicit warning."""
        resolved = self.svc.parse_turns(
            "DISP-M1-04",
            ["该站上述母线能否直接合上接地刀闸？"],
        )
        self.assertTrue(any(w.startswith("UNRESOLVED_PRONOUN:") for w in resolved.warnings))
        self.assertFalse(resolved.is_empty_intent)

    def test_empty_and_punctuation_only_turns_marked_empty_intent(self) -> None:
        """Blank or full-width punctuation-only inputs are flagged as is_empty_intent."""
        resolved = self.svc.parse_turns("DISP-M1-05", ["   　　；；；   "])
        self.assertTrue(resolved.is_empty_intent)
        self.assertIn("EMPTY_QUERY_INTENT", resolved.warnings)

        empty_turns = self.svc.parse_turns("DISP-M1-06", [])
        self.assertTrue(empty_turns.is_empty_intent)
        self.assertIn("EMPTY_CONVERSATION_TURNS", empty_turns.warnings)

    def test_parse_payload_accepts_http_json_shapes(self) -> None:
        """parse_payload handles both string list and dict turn formats."""
        payload = {
            "session_id": "HTTP-M1-01",
            "turns": [
                {"raw_text": "东善桥500kV变电站苏沪联络线准备并列。"},
                {"raw_text": "该站同期装置频差要求是多少？"},
            ],
        }
        resolved = self.svc.parse_payload(payload)
        self.assertEqual(resolved.session_id, "HTTP-M1-01")
        self.assertIn("东善桥变电站", resolved.substations)
        self.assertIn("同期", resolved.switching_tokens)

    def test_normalize_with_offsets_preserves_unicode_boundaries(self) -> None:
        """NormalizedTextMap projects NFKC spans back to original indices accurately."""
        raw = "查询瓶窑５００ｋＶ变电站Ⅱ母"
        text_map = self.svc.normalize_with_offsets(raw)
        idx = text_map.normalized_text.index("500kV")
        self.assertEqual(text_map.verify_slice(idx, idx + 5), "５００ｋＶ")


if __name__ == "__main__":
    unittest.main()
