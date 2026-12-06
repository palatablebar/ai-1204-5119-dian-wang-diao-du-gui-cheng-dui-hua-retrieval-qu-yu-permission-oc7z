"""Public contracts and domain exceptions for M3 protocol_chain_store."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


VALID_TIERS = ("PREFECTURAL", "PROVINCIAL", "REGIONAL", "NATIONAL")
VALID_STATUSES = ("ACTIVE", "REVOKED", "SUPERSEDED", "DRAFT")


class ProtocolValidationError(ValueError):
    """Raised when a protocol revision or ACL rule violates schema or temporal constraints."""


class OptimisticLockError(RuntimeError):
    """Raised when a concurrent update supplies a stale expected_version."""


class EffectivePeriodOverlapError(ValueError):
    """Raised when two active revisions in the same clause family overlap in time."""


def parse_iso_timestamp(value: str | None) -> datetime | None:
    """Parse an ISO-8601 string into a timezone-aware UTC datetime."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class ProtocolRevision:
    """Versioned dispatch protocol clause stored in the SQLite WAL revision chain."""

    clause_id: str
    clause_family_id: str
    revision_id: str
    protocol_code: str
    title: str
    region_code: str
    clearance_tier: str
    substation: str
    voltage_kv: int
    equipment_tags: tuple[str, ...]
    effective_from: str
    effective_to: str | None
    status: str
    revoked_at: str | None
    superseded_by: str | None
    raw_text: str
    version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "clause_family_id": self.clause_family_id,
            "revision_id": self.revision_id,
            "protocol_code": self.protocol_code,
            "title": self.title,
            "region_code": self.region_code,
            "clearance_tier": self.clearance_tier,
            "substation": self.substation,
            "voltage_kv": self.voltage_kv,
            "equipment_tags": list(self.equipment_tags),
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "status": self.status,
            "revoked_at": self.revoked_at,
            "superseded_by": self.superseded_by,
            "raw_text": self.raw_text,
            "version": self.version,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ProtocolRevision":
        raw_voltage = payload.get("voltage_kv", 0)
        if raw_voltage is None or str(raw_voltage).strip() == "":
            voltage_kv = 0  # 0 = voltage-agnostic / jurisdiction-wide umbrella clause
        else:
            voltage_kv = int(raw_voltage)
        return cls(
            clause_id=str(payload["clause_id"]).strip(),
            clause_family_id=str(payload["clause_family_id"]).strip(),
            revision_id=str(payload["revision_id"]).strip(),
            protocol_code=str(payload["protocol_code"]).strip(),
            title=str(payload["title"]).strip(),
            region_code=str(payload["region_code"]).strip().upper(),
            clearance_tier=str(payload["clearance_tier"]).strip().upper(),
            substation=str(payload.get("substation", "") or "").strip(),
            voltage_kv=voltage_kv,
            equipment_tags=tuple(str(tag).strip() for tag in payload.get("equipment_tags", ())),
            effective_from=str(payload["effective_from"]).strip(),
            effective_to=str(payload["effective_to"]).strip() if payload.get("effective_to") else None,
            status=str(payload.get("status", "ACTIVE")).strip().upper(),
            revoked_at=str(payload["revoked_at"]).strip() if payload.get("revoked_at") else None,
            superseded_by=str(payload["superseded_by"]).strip() if payload.get("superseded_by") else None,
            raw_text=str(payload["raw_text"]),
            version=int(payload.get("version", 1)),
        )


@dataclass(frozen=True)
class RegionalAclRule:
    """Regional dispatch ACL policy persisted alongside protocol revisions."""

    rule_id: str
    region_code: str
    min_tier: str
    allowed_prefixes: tuple[str, ...]
    denied_regions: tuple[str, ...] = field(default_factory=tuple)
    restricted_tags: tuple[str, ...] = field(default_factory=tuple)
    version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "region_code": self.region_code,
            "min_tier": self.min_tier,
            "allowed_prefixes": list(self.allowed_prefixes),
            "denied_regions": list(self.denied_regions),
            "restricted_tags": list(self.restricted_tags),
            "version": self.version,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "RegionalAclRule":
        return cls(
            rule_id=str(payload["rule_id"]).strip(),
            region_code=str(payload["region_code"]).strip().upper(),
            min_tier=str(payload["min_tier"]).strip().upper(),
            allowed_prefixes=tuple(str(p).strip().upper() for p in payload.get("allowed_prefixes", ())),
            denied_regions=tuple(str(r).strip().upper() for r in payload.get("denied_regions", ())),
            restricted_tags=tuple(str(t).strip() for t in payload.get("restricted_tags", ())),
            version=int(payload.get("version", 1)),
        )


@dataclass(frozen=True)
class RevokeRevisionRequest:
    """Optimistically-locked request to revoke or supersede an existing protocol revision."""

    clause_id: str
    revision_id: str
    expected_version: int
    revoked_at: str
    superseded_by: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class EditionSnapshot:
    """Consistent read snapshot combining WAL edition, config hash, protocols, and ACL rules."""

    edition: int
    config_hash: str
    updated_at: str
    last_event: str
    revisions: tuple[ProtocolRevision, ...]
    acl_rules: tuple[RegionalAclRule, ...]

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "edition": self.edition,
            "config_hash": self.config_hash,
            "updated_at": self.updated_at,
            "last_event": self.last_event,
            "revision_count": len(self.revisions),
            "acl_rule_count": len(self.acl_rules),
        }
