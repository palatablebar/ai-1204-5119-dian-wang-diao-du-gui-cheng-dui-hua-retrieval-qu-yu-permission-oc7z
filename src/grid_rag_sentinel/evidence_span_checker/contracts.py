"""Public contracts for M6 evidence_span_checker."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class EvidenceSpanCheckError(ValueError):
    """Raised when a cited evidence span fails exact substring restoration against raw_text."""


@dataclass(frozen=True)
class VerifiedEvidenceSentence:
    """Single answer sentence anchored to an exact character span in a valid protocol revision."""

    sentence_index: int
    clause_id: str
    revision_id: str
    protocol_code: str
    region_code: str
    clearance_tier: str
    char_start: int
    char_end: int
    quoted_text: str
    rendered_sentence: str
    exact_match_verified: bool
    matched_terms: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sentence_index": self.sentence_index,
            "clause_id": self.clause_id,
            "revision_id": self.revision_id,
            "protocol_code": self.protocol_code,
            "region_code": self.region_code,
            "clearance_tier": self.clearance_tier,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "quoted_text": self.quoted_text,
            "rendered_sentence": self.rendered_sentence,
            "exact_match_verified": self.exact_match_verified,
            "matched_terms": list(self.matched_terms),
        }


@dataclass(frozen=True)
class GroundedComplianceAnswer:
    """Traceable dispatch response or mandatory refusal when no valid authorized basis exists."""

    session_id: str
    edition: int
    config_hash: str
    operation_at: str
    decision_status: str
    refusal_reason: str | None
    answer_text: str
    sentences: tuple[VerifiedEvidenceSentence, ...]
    all_spans_verbatim_verified: bool
    cited_clause_ids: tuple[str, ...]
    cited_revision_ids: tuple[str, ...]
    obsolete_interception_notices: tuple[str, ...]

    @property
    def is_refused(self) -> bool:
        return self.decision_status == "REFUSED"

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "edition": self.edition,
            "config_hash": self.config_hash,
            "operation_at": self.operation_at,
            "decision_status": self.decision_status,
            "refusal_reason": self.refusal_reason,
            "answer_text": self.answer_text,
            "sentence_count": len(self.sentences),
            "sentences": [sent.to_dict() for sent in self.sentences],
            "all_spans_verbatim_verified": self.all_spans_verbatim_verified,
            "cited_clause_ids": list(self.cited_clause_ids),
            "cited_revision_ids": list(self.cited_revision_ids),
            "obsolete_interception_notices": list(self.obsolete_interception_notices),
        }
