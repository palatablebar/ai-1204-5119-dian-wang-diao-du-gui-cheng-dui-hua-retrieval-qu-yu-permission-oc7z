"""M6: Sentence-level verbatim evidence span verifier and mandatory refusal synthesizer."""

from .contracts import (
    EvidenceSpanCheckError,
    GroundedComplianceAnswer,
    VerifiedEvidenceSentence,
)
from .service import EvidenceSpanCheckerService

__all__ = [
    "EvidenceSpanCheckError",
    "EvidenceSpanCheckerService",
    "GroundedComplianceAnswer",
    "VerifiedEvidenceSentence",
]
