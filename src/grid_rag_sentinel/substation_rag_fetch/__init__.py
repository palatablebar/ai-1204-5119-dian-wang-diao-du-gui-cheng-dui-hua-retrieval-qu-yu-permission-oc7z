"""M4: Hybrid BM25 + switching-term vector RRF retriever with numerical stability and cache invalidation."""

from .contracts import (
    RetrievedClauseHit,
    RetrievalCacheStats,
    RetrievalResult,
)
from .service import SubstationRagFetchService
from .station_context import (
    CONTEXT_EXACT_STATION_VOLTAGE,
    CONTEXT_OTHER_STATION,
    CONTEXT_UMBRELLA_GOVERNANCE,
    CONTEXT_UNCONSTRAINED,
    CONTEXT_VOLTAGE_MISMATCH,
    StationContext,
    build_station_context,
    is_station_agnostic,
    station_name_matches,
)

__all__ = [
    "CONTEXT_EXACT_STATION_VOLTAGE",
    "CONTEXT_OTHER_STATION",
    "CONTEXT_UMBRELLA_GOVERNANCE",
    "CONTEXT_UNCONSTRAINED",
    "CONTEXT_VOLTAGE_MISMATCH",
    "RetrievedClauseHit",
    "RetrievalCacheStats",
    "RetrievalResult",
    "StationContext",
    "SubstationRagFetchService",
    "build_station_context",
    "is_station_agnostic",
    "station_name_matches",
]
