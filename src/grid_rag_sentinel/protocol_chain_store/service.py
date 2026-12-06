"""Public service facade for M3 protocol_chain_store."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from grid_rag_sentinel.core import ProtocolWalDatabase

from .contracts import (
    EditionSnapshot,
    ProtocolRevision,
    RegionalAclRule,
    RevokeRevisionRequest,
)
from .revision_ledger import ProtocolRevisionLedger


class ProtocolChainStoreService:
    """Service coordinating protocol revision commits, revocations, ACL updates, and snapshots."""

    def __init__(
        self,
        db: ProtocolWalDatabase,
        retrieval_config: dict[str, Any] | None = None,
    ) -> None:
        self._ledger = ProtocolRevisionLedger(
            db=db,
            retrieval_config_fingerprint=retrieval_config or {},
        )

    def commit_revision(
        self,
        revision: ProtocolRevision,
        expected_version: int | None = None,
    ) -> tuple[ProtocolRevision, int, str]:
        """Commit a protocol revision with optimistic lock and overlap conflict enforcement."""
        return self._ledger.commit_revision(revision, expected_version=expected_version)

    def revoke_revision(
        self,
        clause_id: str,
        revision_id: str,
        expected_version: int,
        revoked_at: str,
        superseded_by: str | None = None,
        reason: str = "",
    ) -> tuple[ProtocolRevision, int, str]:
        """Revoke an active protocol revision and propagate new edition & config_hash."""
        req = RevokeRevisionRequest(
            clause_id=clause_id,
            revision_id=revision_id,
            expected_version=expected_version,
            revoked_at=revoked_at,
            superseded_by=superseded_by,
            reason=reason,
        )
        return self._ledger.revoke_revision(req)

    def commit_acl_rule(
        self,
        rule: RegionalAclRule,
        expected_version: int | None = None,
    ) -> tuple[RegionalAclRule, int, str]:
        """Commit a regional ACL policy rule and recompute config_hash."""
        return self._ledger.commit_acl_rule(rule, expected_version=expected_version)

    def get_snapshot(self) -> EditionSnapshot:
        """Fetch current WAL edition, config_hash, protocol revisions, and ACL rules."""
        return self._ledger.read_snapshot()

    def seed_from_dataset(self, dataset_path: str | Path) -> EditionSnapshot:
        """Idempotently load ACL rules and protocol revisions from a JSON fixture."""
        payload = json.loads(Path(dataset_path).read_text(encoding="utf-8"))
        existing = self.get_snapshot()
        existing_acl_ids = {rule.rule_id for rule in existing.acl_rules}
        existing_rev_keys = {(rev.clause_id, rev.revision_id) for rev in existing.revisions}

        for raw_acl in payload.get("acl_rules", ()):
            rule = RegionalAclRule.from_dict(raw_acl)
            if rule.rule_id not in existing_acl_ids:
                self.commit_acl_rule(rule, expected_version=0)

        for raw_rev in payload.get("protocol_revisions", ()):
            rev = ProtocolRevision.from_dict(raw_rev)
            if (rev.clause_id, rev.revision_id) not in existing_rev_keys:
                self.commit_revision(rev, expected_version=0)

        return self.get_snapshot()

    def find_revision(self, clause_id: str, revision_id: str) -> ProtocolRevision | None:
        """Look up a specific protocol revision in the current snapshot."""
        snapshot = self.get_snapshot()
        for rev in snapshot.revisions:
            if rev.clause_id == clause_id and rev.revision_id == revision_id:
                return rev
        return None
