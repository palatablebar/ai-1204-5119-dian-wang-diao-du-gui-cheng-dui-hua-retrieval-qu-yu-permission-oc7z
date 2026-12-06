"""M4: Hybrid BM25 + switching-term vector RRF retriever with numerical stability and cache invalidation."""

from .contracts import (
    RetrievedClauseHit,
    RetrievalCacheStats,
    RetrievalResult,
)
from .service import SubstationRagFetchService

__all__ = [
    "RetrievalCacheStats",
    "RetrievalResult",
    "RetrievedClauseHit",
    "SubstationRagFetchService",
]
