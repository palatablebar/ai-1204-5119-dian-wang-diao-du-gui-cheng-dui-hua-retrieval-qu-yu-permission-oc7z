"""Temporal lifecycle guard that blocks revoked, superseded, expired, and future clauses."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Sequence

from grid_rag_sentinel.protocol_chain_store.contracts import (
    EditionSnapshot,
    ProtocolRevision,
    parse_iso_timestamp,
)
from grid_rag_sentinel.substation_rag_fetch.contracts import (
    RetrievalResult,
    RetrievedClauseHit,
)

from .contracts import (
    DroppedClauseRecord,
    LifecycleFilterResult,
    ValidClauseCandidate,
)


def _is_revision_active_at(rev: ProtocolRevision, op_dt: datetime) -> bool:
    if rev.status != "ACTIVE":
        return False
    if rev.revoked_at is not None:
        rev_dt = parse_iso_timestamp(rev.revoked_at)
        if rev_dt is not None and rev_dt <= op_dt:
            return False
    start_dt = parse_iso_timestamp(rev.effective_from)
    if start_dt is None or op_dt < start_dt:
        return False
    end_dt = parse_iso_timestamp(rev.effective_to)
    if end_dt is not None and op_dt >= end_dt:
        return False
    return True


def _build_drop_record(rev: ProtocolRevision, reason: str, detail: str) -> DroppedClauseRecord:
    return DroppedClauseRecord(
        clause_id=rev.clause_id,
        revision_id=rev.revision_id,
        protocol_code=rev.protocol_code,
        clause_family_id=rev.clause_family_id,
        drop_reason=reason,
        effective_from=rev.effective_from,
        effective_to=rev.effective_to,
        revoked_at=rev.revoked_at,
        superseded_by=rev.superseded_by,
        detail=detail,
    )


class ClauseLifecycleGuard:
    """Fail-closed temporal validator that strips obsolete or premature switching instructions."""

    def evaluate_hit(
        self,
        hit: RetrievedClauseHit,
        op_dt: datetime,
        active_by_id: dict[tuple[str, str], ProtocolRevision],
    ) -> DroppedClauseRecord | None:
        """Inspect one retrieved hit against operation_at; return DroppedClauseRecord if invalid."""
        rev = hit.revision

        if rev.status == "REVOKED":
            return _build_drop_record(
                rev,
                "REVOKED_STATUS",
                f"Clause {rev.protocol_code} ({rev.revision_id}) is permanently REVOKED.",
            )

        if rev.revoked_at is not None:
            revoked_dt = parse_iso_timestamp(rev.revoked_at)
            if revoked_dt is not None and revoked_dt <= op_dt:
                return _build_drop_record(
                    rev,
                    "REVOKED_AT_OPERATION_TIME",
                    f"Clause {rev.protocol_code} was revoked at {rev.revoked_at} <= operation_at.",
                )

        if rev.status == "DRAFT":
            return _build_drop_record(
                rev,
                "DRAFT_NOT_RELEASED",
                f"Clause {rev.protocol_code} ({rev.revision_id}) is still DRAFT.",
            )

        if rev.status == "SUPERSEDED":
            return _build_drop_record(
                rev,
                "SUPERSEDED_STATUS",
                f"Clause {rev.protocol_code} ({rev.revision_id}) was superseded by {rev.superseded_by}.",
            )

        if rev.superseded_by:
            successor = active_by_id.get((rev.clause_id, rev.superseded_by))
            if successor is not None and _is_revision_active_at(successor, op_dt):
                return _build_drop_record(
                    rev,
                    "SUPERSEDED_BY_ACTIVE_REVISION",
                    f"Clause {rev.revision_id} is superseded by active revision {rev.superseded_by}.",
                )

        start_dt = parse_iso_timestamp(rev.effective_from)
        if start_dt is None:
            return _build_drop_record(
                rev,
                "MALFORMED_EFFECTIVE_FROM",
                f"Unparseable effective_from: {rev.effective_from}",
            )
        if op_dt < start_dt:
            return _build_drop_record(
                rev,
                "NOT_YET_EFFECTIVE",
                f"Clause {rev.protocol_code} does not take effect until {rev.effective_from}.",
            )

        end_dt = parse_iso_timestamp(rev.effective_to)
        if end_dt is not None and op_dt >= end_dt:
            return _build_drop_record(
                rev,
                "EXPIRED_AT_OPERATION_TIME",
                f"Clause {rev.protocol_code} expired at {rev.effective_to} (half-open end).",
            )

        return None

    def filter_retrieval(
        self,
        retrieval: RetrievalResult,
        operation_at: str,
        snapshot: EditionSnapshot | None = None,
    ) -> LifecycleFilterResult:
        """Drop revoked, superseded, expired, and future hits at the exact operation timestamp."""
        try:
            op_dt = parse_iso_timestamp(operation_at)
        except ValueError:
            op_dt = None

        if op_dt is None:
            dropped = tuple(
                _build_drop_record(
                    hit.revision,
                    "INVALID_OPERATION_TIME",
                    f"Cannot validate clause validity with malformed operation_at={operation_at!r}.",
                )
                for hit in retrieval.hits
            )
            return LifecycleFilterResult(
                status="INVALID_OPERATION_TIME",
                operation_at=str(operation_at),
                edition=retrieval.edition,
                config_hash=retrieval.config_hash,
                valid_candidates=(),
                dropped_clauses=dropped,
                blocked_obsolete_alerts=("Malformed operation_at timestamp; fail-closed block active.",),
            )

        if not retrieval.hits:
            return LifecycleFilterResult(
                status=f"UPSTREAM_{retrieval.status}",
                operation_at=operation_at,
                edition=retrieval.edition,
                config_hash=retrieval.config_hash,
                valid_candidates=(),
                dropped_clauses=(),
                blocked_obsolete_alerts=(),
            )

        # Build lookup index of latest snapshot revisions for superseded_by chain checks.
        active_by_id: dict[tuple[str, str], ProtocolRevision] = {}
        if snapshot is not None:
            for rev in snapshot.revisions:
                active_by_id[(rev.clause_id, rev.revision_id)] = rev
        for hit in retrieval.hits:
            active_by_id.setdefault((hit.revision.clause_id, hit.revision.revision_id), hit.revision)

        survivors: list[RetrievedClauseHit] = []
        dropped: list[DroppedClauseRecord] = []
        alerts: list[str] = []

        for hit in retrieval.hits:
            # Refresh from snapshot if present so WAL revocation is immediately honored.
            latest_rev = active_by_id.get((hit.revision.clause_id, hit.revision.revision_id), hit.revision)
            refreshed_hit = RetrievedClauseHit(
                revision=latest_rev,
                bm25_score=hit.bm25_score,
                vector_score=hit.vector_score,
                lexical_rank=hit.lexical_rank,
                vector_rank=hit.vector_rank,
                rrf_score=hit.rrf_score,
                calibrated_weight=hit.calibrated_weight,
                matched_terms=hit.matched_terms,
            )
            drop_rec = self.evaluate_hit(refreshed_hit, op_dt, active_by_id)
            if drop_rec is not None:
                dropped.append(drop_rec)
                alerts.append(
                    f"已阻断失效/未生效规程 {drop_rec.protocol_code}({drop_rec.revision_id})：{drop_rec.drop_reason}"
                )
            else:
                survivors.append(refreshed_hit)

        # Family-level deduplication: keep only the newest effective revision per (family, region).
        deduped = self._deduplicate_by_family(survivors, dropped, alerts)

        if not deduped:
            return LifecycleFilterResult(
                status="ALL_HITS_REVOKED_OR_INACTIVE",
                operation_at=operation_at,
                edition=retrieval.edition,
                config_hash=retrieval.config_hash,
                valid_candidates=(),
                dropped_clauses=tuple(dropped),
                blocked_obsolete_alerts=tuple(alerts),
            )

        raw_weights = [max(0.0, hit.rrf_score) for hit in deduped]
        total_w = sum(raw_weights)
        if not math.isfinite(total_w) or total_w <= 1e-12:
            norm_weights = [1.0 / len(deduped)] * len(deduped)
        else:
            norm_weights = [w / total_w for w in raw_weights]

        candidates = tuple(
            ValidClauseCandidate(
                revision=hit.revision,
                rrf_score=hit.rrf_score,
                bm25_score=hit.bm25_score,
                vector_score=hit.vector_score,
                normalized_weight=norm_weights[idx],
                matched_terms=hit.matched_terms,
            )
            for idx, hit in enumerate(deduped)
        )
        return LifecycleFilterResult(
            status="VALID_EVIDENCE_AVAILABLE",
            operation_at=operation_at,
            edition=retrieval.edition,
            config_hash=retrieval.config_hash,
            valid_candidates=candidates,
            dropped_clauses=tuple(dropped),
            blocked_obsolete_alerts=tuple(alerts),
        )

    def _deduplicate_by_family(
        self,
        survivors: Sequence[RetrievedClauseHit],
        dropped: list[DroppedClauseRecord],
        alerts: list[str],
    ) -> list[RetrievedClauseHit]:
        best_by_family: dict[tuple[str, str], RetrievedClauseHit] = {}
        for hit in survivors:
            fam_key = (hit.revision.clause_family_id, hit.revision.region_code)
            incumbent = best_by_family.get(fam_key)
            if incumbent is None:
                best_by_family[fam_key] = hit
                continue
            cand_start = parse_iso_timestamp(hit.revision.effective_from)
            inc_start = parse_iso_timestamp(incumbent.revision.effective_from)
            cand_rank = (cand_start or datetime.min, hit.revision.version, hit.revision.revision_id)
            inc_rank = (inc_start or datetime.min, incumbent.revision.version, incumbent.revision.revision_id)
            if cand_rank > inc_rank:
                dropped.append(
                    _build_drop_record(
                        incumbent.revision,
                        "SUPERSEDED_IN_FAMILY",
                        f"Replaced by newer active revision {hit.revision.revision_id} in family {fam_key[0]}.",
                    )
                )
                alerts.append(
                    f"同族旧版规程 {incumbent.revision.protocol_code}({incumbent.revision.revision_id}) 已被新版替代"
                )
                best_by_family[fam_key] = hit
            else:
                dropped.append(
                    _build_drop_record(
                        hit.revision,
                        "SUPERSEDED_IN_FAMILY",
                        f"Replaced by newer active revision {incumbent.revision.revision_id} in family {fam_key[0]}.",
                    )
                )
        kept_ids = {(h.revision.clause_id, h.revision.revision_id) for h in best_by_family.values()}
        return [h for h in survivors if (h.revision.clause_id, h.revision.revision_id) in kept_ids]
