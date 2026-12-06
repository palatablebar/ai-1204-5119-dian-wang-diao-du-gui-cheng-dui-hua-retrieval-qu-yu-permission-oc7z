"""M1: Power grid dispatcher multi-turn coreference parser with character-level offset mapping."""

from .contracts import (
    CorefResolution,
    DialogueTurn,
    EntityOffsetSpan,
    NormalizedTextMap,
    ParseTurnRequest,
    ResolvedDispatchQuery,
    StationVoltageBinding,
)
from .service import DispatchTurnParserService

__all__ = [
    "CorefResolution",
    "DialogueTurn",
    "DispatchTurnParserService",
    "EntityOffsetSpan",
    "NormalizedTextMap",
    "ParseTurnRequest",
    "ResolvedDispatchQuery",
    "StationVoltageBinding",
]
