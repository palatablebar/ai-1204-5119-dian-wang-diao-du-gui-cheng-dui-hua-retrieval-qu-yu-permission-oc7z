"""Public service facade for M6 evidence_span_checker."""

from __future__ import annotations

from typing import Any, Mapping

from grid_rag_sentinel.dispatch_turn_parser.contracts import ResolvedDispatchQuery
from grid_rag_sentinel.revoked_clause_drop.contracts import LifecycleFilterResult

from .contracts import GroundedComplianceAnswer, VerifiedEvidenceSentence
from .span_verifier import EvidenceSpanVerifier, verify_span_against_raw


class EvidenceSpanCheckerService:
    """Facade exposing verbatim evidence verification and grounded dispatch answer synthesis."""

    def __init__(self, evidence_config: Mapping[str, Any] | None = None) -> None:
        cfg = evidence_config or {}
        self._verifier = EvidenceSpanVerifier(
            min_span_chars=int(cfg.get("min_span_chars", 8)),
            max_sentences=int(cfg.get("max_sentences", 4)),
            require_exact_substring=bool(cfg.get("require_exact_substring", True)),
            refuse_when_empty=bool(cfg.get("refuse_when_empty", True)),
        )

    def synthesize_answer(
        self,
        query: ResolvedDispatchQuery,
        lifecycle: LifecycleFilterResult,
    ) -> GroundedComplianceAnswer:
        """Build a sentence-verified answer or mandatory refusal from M5 surviving clauses."""
        return self._verifier.synthesize_and_verify(query=query, lifecycle=lifecycle)

    def verify_answer_integrity(
        self,
        answer: GroundedComplianceAnswer,
        lifecycle: LifecycleFilterResult,
    ) -> bool:
        """Re-check every sentence span against raw_text of valid active clauses."""
        return self._verifier.assert_all_spans_verbatim(answer=answer, lifecycle=lifecycle)

    def verify_custom_span(
        self,
        raw_text: str,
        char_start: int,
        char_end: int,
        quoted_text: str,
    ) -> bool:
        """Verify an arbitrary character-offset quote against unmodified raw_text."""
        return verify_span_against_raw(raw_text, char_start, char_end, quoted_text)

    def summarize_citations(self, answer: GroundedComplianceAnswer) -> list[dict[str, Any]]:
        """Extract compact citation metadata for audit reporting."""
        return [
            {
                "sentence_index": s.sentence_index,
                "clause_id": s.clause_id,
                "revision_id": s.revision_id,
                "protocol_code": s.protocol_code,
                "span": [s.char_start, s.char_end],
                "verified": s.exact_match_verified,
            }
            for s in answer.sentences
        ]
