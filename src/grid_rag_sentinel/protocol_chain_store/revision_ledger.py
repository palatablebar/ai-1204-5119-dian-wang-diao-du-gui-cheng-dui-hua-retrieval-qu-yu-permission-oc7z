"""Transactional protocol revision ledger enforcing , , and ."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from typing import Any

from grid_rag_sentinel.core import ProtocolWalDatabase

from .contracts import (
    VALID_STATUSES,
    VALID_TIERS,
    EditionSnapshot,
    EffectivePeriodOverlapError,
    OptimisticLockError,
    ProtocolRevision,
    ProtocolValidationError,
    RegionalAclRule,
    RevokeRevisionRequest,
    parse_iso_timestamp,
)


def _utc_iso_now() -> str:
    from datetime import timezone

    return datetime.now(timezone.utc).isoformat()


def _intervals_overlap(
    start_a: datetime,
    end_a: datetime | None,
    start_b: datetime,
    end_b: datetime | None,
) -> bool:
    """Check half-open interval overlap [start_a, end_a) vs [start_b, end_b)."""
    if end_a is not None and end_a <= start_b:
        return False
    if end_b is not None and end_b <= start_a:
        return False
    return True


def _row_to_revision(row: sqlite3.Row) -> ProtocolRevision:
    return ProtocolRevision(
        clause_id=str(row["clause_id"]),
        clause_family_id=str(row["clause_family_id"]),
        revision_id=str(row["revision_id"]),
        protocol_code=str(row["protocol_code"]),
        title=str(row["title"]),
        region_code=str(row["region_code"]),
        clearance_tier=str(row["clearance_tier"]),
        substation=str(row["substation"]),
        voltage_kv=int(row["voltage_kv"]),
        equipment_tags=tuple(json.loads(str(row["equipment_tags_json"]))),
        effective_from=str(row["effective_from"]),
        effective_to=str(row["effective_to"]) if row["effective_to"] is not None else None,
        status=str(row["status"]),
        revoked_at=str(row["revoked_at"]) if row["revoked_at"] is not None else None,
        superseded_by=str(row["superseded_by"]) if row["superseded_by"] is not None else None,
        raw_text=str(row["raw_text"]),
        version=int(row["version"]),
    )


def _row_to_acl(row: sqlite3.Row) -> RegionalAclRule:
    return RegionalAclRule(
        rule_id=str(row["rule_id"]),
        region_code=str(row["region_code"]),
        min_tier=str(row["min_tier"]),
        allowed_prefixes=tuple(json.loads(str(row["allowed_prefixes_json"]))),
        denied_regions=tuple(json.loads(str(row["denied_regions_json"]))),
        restricted_tags=tuple(json.loads(str(row["restricted_tags_json"]))),
        version=int(row["version"]),
    )


class ProtocolRevisionLedger:
    """SQLite WAL revision manager with optimistic concurrency and config hash propagation."""

    def __init__(
        self,
        db: ProtocolWalDatabase,
        retrieval_config_fingerprint: dict[str, Any] | None = None,
    ) -> None:
        self.db = db
        self._retrieval_fingerprint = retrieval_config_fingerprint or {}

    def _validate_revision(self, rev: ProtocolRevision) -> tuple[datetime, datetime | None]:
        if not rev.clause_id or not rev.revision_id or not rev.clause_family_id:
            raise ProtocolValidationError("clause_id, revision_id, and clause_family_id are required")
        if rev.clearance_tier not in VALID_TIERS:
            raise ProtocolValidationError(f"Unsupported clearance_tier: {rev.clearance_tier}")
        if rev.status not in VALID_STATUSES:
            raise ProtocolValidationError(f"Unsupported status: {rev.status}")
        if not rev.raw_text.strip():
            raise ProtocolValidationError("raw_text cannot be empty")
        start_dt = parse_iso_timestamp(rev.effective_from)
        if start_dt is None:
            raise ProtocolValidationError("effective_from must be a valid ISO-8601 timestamp")
        end_dt = parse_iso_timestamp(rev.effective_to)
        if end_dt is not None and end_dt <= start_dt:
            raise ProtocolValidationError(
                f"Invalid half-open effective period: effective_from ({rev.effective_from}) >= effective_to ({rev.effective_to})"
            )
        if rev.revoked_at is not None and parse_iso_timestamp(rev.revoked_at) is None:
            raise ProtocolValidationError(f"Invalid revoked_at timestamp: {rev.revoked_at}")
        return start_dt, end_dt

    def _validate_acl(self, rule: RegionalAclRule) -> None:
        if not rule.rule_id or not rule.region_code:
            raise ProtocolValidationError("rule_id and region_code are required")
        if rule.min_tier not in VALID_TIERS:
            raise ProtocolValidationError(f"Unsupported min_tier: {rule.min_tier}")
        if not rule.allowed_prefixes:
            raise ProtocolValidationError("allowed_prefixes must be non-empty")

    def _compute_config_hash(self, conn: sqlite3.Connection) -> str:
        """Compute deterministic SHA-256 hash over active state for cache invalidation."""
        rev_rows = conn.execute(
            """
            SELECT clause_id, revision_id, clause_family_id, region_code, clearance_tier,
                   effective_from, effective_to, status, revoked_at, superseded_by, version, raw_text
            FROM protocol_revisions
            ORDER BY clause_id ASC, revision_id ASC
            """
        ).fetchall()
        acl_rows = conn.execute(
            """
            SELECT rule_id, region_code, min_tier, allowed_prefixes_json,
                   denied_regions_json, restricted_tags_json, version
            FROM acl_rules
            ORDER BY rule_id ASC
            """
        ).fetchall()
        material = {
            "retrieval_config": self._retrieval_fingerprint,
            "revisions": [dict(r) for r in rev_rows],
            "acl_rules": [dict(r) for r in acl_rows],
        }
        encoded = json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _bump_edition(self, conn: sqlite3.Connection, event_name: str) -> tuple[int, str, str]:
        row = conn.execute("SELECT edition FROM system_edition WHERE singleton_id = 1").fetchone()
        next_edition = (int(row["edition"]) if row is not None else 0) + 1
        new_hash = self._compute_config_hash(conn)
        now_ts = _utc_iso_now()
        conn.execute(
            """
            UPDATE system_edition
            SET edition = ?, config_hash = ?, updated_at = ?, last_event = ?
            WHERE singleton_id = 1
            """,
            (next_edition, new_hash, now_ts, event_name),
        )
        return next_edition, new_hash, now_ts

    def _check_overlap_conflict(
        self,
        conn: sqlite3.Connection,
        rev: ProtocolRevision,
        start_dt: datetime,
        end_dt: datetime | None,
    ) -> None:
        """Reject overlapping active effective intervals in the same clause family & region."""
        if rev.status != "ACTIVE":
            return
        peers = conn.execute(
            """
            SELECT clause_id, revision_id, effective_from, effective_to, status
            FROM protocol_revisions
            WHERE clause_family_id = ? AND region_code = ? AND status = 'ACTIVE'
            """,
            (rev.clause_family_id, rev.region_code),
        ).fetchall()
        for peer in peers:
            if peer["clause_id"] == rev.clause_id and peer["revision_id"] == rev.revision_id:
                continue
            peer_start = parse_iso_timestamp(str(peer["effective_from"]))
            peer_end = parse_iso_timestamp(str(peer["effective_to"])) if peer["effective_to"] else None
            if peer_start is not None and _intervals_overlap(start_dt, end_dt, peer_start, peer_end):
                raise EffectivePeriodOverlapError(
                    f"Effective period overlap for family={rev.clause_family_id} region={rev.region_code}: "
                    f"{rev.revision_id}[{rev.effective_from}, {rev.effective_to}) conflicts with "
                    f"{peer['revision_id']}[{peer['effective_from']}, {peer['effective_to']})"
                )

    def commit_revision(
        self,
        rev: ProtocolRevision,
        expected_version: int | None = None,
    ) -> tuple[ProtocolRevision, int, str]:
        """Insert or update a protocol revision with optimistic lock and overlap guard."""
        start_dt, end_dt = self._validate_revision(rev)

        def _tx(conn: sqlite3.Connection) -> tuple[ProtocolRevision, int, str]:
            existing = conn.execute(
                "SELECT version FROM protocol_revisions WHERE clause_id = ? AND revision_id = ?",
                (rev.clause_id, rev.revision_id),
            ).fetchone()
            now_ts = _utc_iso_now()
            if existing is None:
                if expected_version is not None and expected_version != 0:
                    raise OptimisticLockError(
                        f"Expected version {expected_version} for missing revision {rev.clause_id}/{rev.revision_id}"
                    )
                self._check_overlap_conflict(conn, rev, start_dt, end_dt)
                next_version = max(1, rev.version)
                conn.execute(
                    """
                    INSERT INTO protocol_revisions (
                        clause_id, revision_id, clause_family_id, protocol_code, title,
                        region_code, clearance_tier, substation, voltage_kv, equipment_tags_json,
                        effective_from, effective_to, status, revoked_at, superseded_by,
                        raw_text, version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rev.clause_id,
                        rev.revision_id,
                        rev.clause_family_id,
                        rev.protocol_code,
                        rev.title,
                        rev.region_code,
                        rev.clearance_tier,
                        rev.substation,
                        rev.voltage_kv,
                        json.dumps(list(rev.equipment_tags), ensure_ascii=False),
                        rev.effective_from,
                        rev.effective_to,
                        rev.status,
                        rev.revoked_at,
                        rev.superseded_by,
                        rev.raw_text,
                        next_version,
                        now_ts,
                    ),
                )
            else:
                current_version = int(existing["version"])
                if expected_version is None or expected_version != current_version:
                    raise OptimisticLockError(
                        f"Optimistic lock conflict on {rev.clause_id}/{rev.revision_id}: "
                        f"expected_version={expected_version}, actual_version={current_version}"
                    )
                self._check_overlap_conflict(conn, rev, start_dt, end_dt)
                next_version = current_version + 1
                conn.execute(
                    """
                    UPDATE protocol_revisions
                    SET clause_family_id = ?, protocol_code = ?, title = ?, region_code = ?,
                        clearance_tier = ?, substation = ?, voltage_kv = ?, equipment_tags_json = ?,
                        effective_from = ?, effective_to = ?, status = ?, revoked_at = ?,
                        superseded_by = ?, raw_text = ?, version = ?, updated_at = ?
                    WHERE clause_id = ? AND revision_id = ? AND version = ?
                    """,
                    (
                        rev.clause_family_id,
                        rev.protocol_code,
                        rev.title,
                        rev.region_code,
                        rev.clearance_tier,
                        rev.substation,
                        rev.voltage_kv,
                        json.dumps(list(rev.equipment_tags), ensure_ascii=False),
                        rev.effective_from,
                        rev.effective_to,
                        rev.status,
                        rev.revoked_at,
                        rev.superseded_by,
                        rev.raw_text,
                        next_version,
                        now_ts,
                        rev.clause_id,
                        rev.revision_id,
                        current_version,
                    ),
                )
            edition, config_hash, _ = self._bump_edition(
                conn, f"COMMIT_REVISION:{rev.clause_id}/{rev.revision_id}"
            )
            saved_row = conn.execute(
                "SELECT * FROM protocol_revisions WHERE clause_id = ? AND revision_id = ?",
                (rev.clause_id, rev.revision_id),
            ).fetchone()
            return _row_to_revision(saved_row), edition, config_hash

        return self.db.run_write_transaction(_tx)

    def revoke_revision(
        self, req: RevokeRevisionRequest
    ) -> tuple[ProtocolRevision, int, str]:
        """Mark a revision REVOKED under optimistic version check and bump edition/config_hash."""
        if parse_iso_timestamp(req.revoked_at) is None:
            raise ProtocolValidationError(f"Invalid revoked_at timestamp: {req.revoked_at}")

        def _tx(conn: sqlite3.Connection) -> tuple[ProtocolRevision, int, str]:
            row = conn.execute(
                "SELECT * FROM protocol_revisions WHERE clause_id = ? AND revision_id = ?",
                (req.clause_id, req.revision_id),
            ).fetchone()
            if row is None:
                raise ProtocolValidationError(f"Revision not found: {req.clause_id}/{req.revision_id}")
            current_version = int(row["version"])
            if current_version != req.expected_version:
                raise OptimisticLockError(
                    f"Optimistic lock conflict revoking {req.clause_id}/{req.revision_id}: "
                    f"expected_version={req.expected_version}, actual_version={current_version}"
                )
            next_version = current_version + 1
            now_ts = _utc_iso_now()
            conn.execute(
                """
                UPDATE protocol_revisions
                SET status = 'REVOKED', revoked_at = ?, effective_to = COALESCE(effective_to, ?),
                    superseded_by = COALESCE(?, superseded_by), version = ?, updated_at = ?
                WHERE clause_id = ? AND revision_id = ? AND version = ?
                """,
                (
                    req.revoked_at,
                    req.revoked_at,
                    req.superseded_by,
                    next_version,
                    now_ts,
                    req.clause_id,
                    req.revision_id,
                    current_version,
                ),
            )
            edition, config_hash, _ = self._bump_edition(
                conn, f"REVOKE_REVISION:{req.clause_id}/{req.revision_id}"
            )
            updated = conn.execute(
                "SELECT * FROM protocol_revisions WHERE clause_id = ? AND revision_id = ?",
                (req.clause_id, req.revision_id),
            ).fetchone()
            return _row_to_revision(updated), edition, config_hash

        return self.db.run_write_transaction(_tx)

    def commit_acl_rule(
        self,
        rule: RegionalAclRule,
        expected_version: int | None = None,
    ) -> tuple[RegionalAclRule, int, str]:
        """Insert or update a regional ACL rule with optimistic lock and config_hash refresh."""
        self._validate_acl(rule)

        def _tx(conn: sqlite3.Connection) -> tuple[RegionalAclRule, int, str]:
            existing = conn.execute(
                "SELECT version FROM acl_rules WHERE rule_id = ?", (rule.rule_id,)
            ).fetchone()
            now_ts = _utc_iso_now()
            if existing is None:
                if expected_version is not None and expected_version != 0:
                    raise OptimisticLockError(
                        f"Expected version {expected_version} for missing ACL rule {rule.rule_id}"
                    )
                next_version = max(1, rule.version)
                conn.execute(
                    """
                    INSERT INTO acl_rules (
                        rule_id, region_code, min_tier, allowed_prefixes_json,
                        denied_regions_json, restricted_tags_json, version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rule.rule_id,
                        rule.region_code,
                        rule.min_tier,
                        json.dumps(list(rule.allowed_prefixes), ensure_ascii=False),
                        json.dumps(list(rule.denied_regions), ensure_ascii=False),
                        json.dumps(list(rule.restricted_tags), ensure_ascii=False),
                        next_version,
                        now_ts,
                    ),
                )
            else:
                current_version = int(existing["version"])
                if expected_version is None or expected_version != current_version:
                    raise OptimisticLockError(
                        f"Optimistic lock conflict on ACL rule {rule.rule_id}: "
                        f"expected_version={expected_version}, actual_version={current_version}"
                    )
                next_version = current_version + 1
                conn.execute(
                    """
                    UPDATE acl_rules
                    SET region_code = ?, min_tier = ?, allowed_prefixes_json = ?,
                        denied_regions_json = ?, restricted_tags_json = ?, version = ?, updated_at = ?
                    WHERE rule_id = ? AND version = ?
                    """,
                    (
                        rule.region_code,
                        rule.min_tier,
                        json.dumps(list(rule.allowed_prefixes), ensure_ascii=False),
                        json.dumps(list(rule.denied_regions), ensure_ascii=False),
                        json.dumps(list(rule.restricted_tags), ensure_ascii=False),
                        next_version,
                        now_ts,
                        rule.rule_id,
                        current_version,
                    ),
                )
            edition, config_hash, _ = self._bump_edition(conn, f"COMMIT_ACL:{rule.rule_id}")
            saved = conn.execute("SELECT * FROM acl_rules WHERE rule_id = ?", (rule.rule_id,)).fetchone()
            return _row_to_acl(saved), edition, config_hash

        return self.db.run_write_transaction(_tx)

    def read_snapshot(self) -> EditionSnapshot:
        """Read a consistent snapshot of edition, config_hash, protocol revisions, and ACL rules."""
        with self.db.read_connection() as conn:
            ed = conn.execute(
                "SELECT edition, config_hash, updated_at, last_event FROM system_edition WHERE singleton_id = 1"
            ).fetchone()
            revs = conn.execute(
                "SELECT * FROM protocol_revisions ORDER BY clause_id ASC, revision_id ASC"
            ).fetchall()
            acls = conn.execute("SELECT * FROM acl_rules ORDER BY rule_id ASC").fetchall()
            return EditionSnapshot(
                edition=int(ed["edition"]),
                config_hash=str(ed["config_hash"]),
                updated_at=str(ed["updated_at"]),
                last_event=str(ed["last_event"]),
                revisions=tuple(_row_to_revision(r) for r in revs),
                acl_rules=tuple(_row_to_acl(a) for a in acls),
            )
