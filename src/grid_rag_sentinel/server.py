"""Pure stdlib ThreadingHTTPServer exposing M1..M7 REST endpoints for grid_rag_sentinel."""

from __future__ import annotations

import argparse
import json
import os
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import parse_qs, urlparse

from grid_rag_sentinel.core import ProtocolWalDatabase, load_runtime_config
from grid_rag_sentinel.grid_compliance_log.contracts import CompliancePipelineRequest
from grid_rag_sentinel.grid_compliance_log.service import GridComplianceLogService
from grid_rag_sentinel.protocol_chain_store.contracts import (
    EffectivePeriodOverlapError,
    OptimisticLockError,
    ProtocolRevision,
    ProtocolValidationError,
    RegionalAclRule,
)
from grid_rag_sentinel.region_clearance_gate.contracts import ClearancePrincipal

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SEED_PATH = PROJECT_ROOT / "sample_data" / "grid_protocols_normal.json"

REGISTERED_ROUTES: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "module": "core", "summary": "Liveness, WAL mode, edition, config hash"},
    {"method": "GET", "path": "/routes", "module": "core", "summary": "List registered HTTP API routes"},
    {"method": "POST", "path": "/api/turns/parse", "module": "M1", "summary": "Resolve multi-turn coreferences and char offsets"},
    {"method": "POST", "path": "/api/clearance/prune", "module": "M2", "summary": "Run regional ACL pre-filter for a dispatcher"},
    {"method": "GET", "path": "/api/protocols/snapshot", "module": "M3", "summary": "Inspect current WAL edition and protocol chain"},
    {"method": "POST", "path": "/api/protocols/revisions", "module": "M3", "summary": "Commit protocol revision with optimistic lock & overlap guard"},
    {"method": "POST", "path": "/api/protocols/revoke", "module": "M3", "summary": "Revoke protocol revision and invalidate downstream caches"},
    {"method": "POST", "path": "/api/protocols/acl", "module": "M3", "summary": "Commit regional ACL policy rule"},
    {"method": "GET", "path": "/api/retrieval/cache-stats", "module": "M4", "summary": "Inspect edition/config_hash retrieval cache stats"},
    {"method": "POST", "path": "/api/compliance/query", "module": "M1-M7", "summary": "Execute compliance-verified RAG query and audit log"},
    {"method": "GET", "path": "/api/compliance/audits", "module": "M7", "summary": "List persisted compliance audit records"},
)


class GridSentinelHttpServer(ThreadingHTTPServer):
    """ThreadingHTTPServer bound to a GridComplianceLogService instance."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        service: GridComplianceLogService,
        export_dir: Path | None = None,
    ) -> None:
        self.service = service
        self.export_dir = export_dir
        super().__init__(server_address, GridSentinelRequestHandler)


class GridSentinelRequestHandler(BaseHTTPRequestHandler):
    """JSON HTTP handler dispatching M1..M7 compliance operations."""

    server: GridSentinelHttpServer

    def log_message(self, format: str, *args: Any) -> None:
        if os.environ.get("GRID_RAG_QUIET_HTTP", "0") == "1":
            return
        super().log_message(format, *args)

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON request body must be an object")
        return parsed

    def do_GET(self) -> None:
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        params = parse_qs(parsed_url.query)
        svc = self.server.service

        if path == "/healthz":
            snap = svc.protocol_store.get_snapshot()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "grid-rag-sentinel",
                    "wal_journal_mode": svc.db.read_journal_mode(),
                    "edition": snap.edition,
                    "config_hash": snap.config_hash,
                    "revision_count": len(snap.revisions),
                },
            )
            return

        if path == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": list(REGISTERED_ROUTES)})
            return

        if path == "/api/protocols/snapshot":
            snap = svc.protocol_store.get_snapshot()
            self._send_json(
                HTTPStatus.OK,
                {
                    "summary": snap.to_summary_dict(),
                    "revisions": [r.to_dict() for r in snap.revisions],
                    "acl_rules": [a.to_dict() for a in snap.acl_rules],
                },
            )
            return

        if path == "/api/retrieval/cache-stats":
            self._send_json(HTTPStatus.OK, svc.rag_fetch.get_cache_stats().to_dict())
            return

        if path == "/api/compliance/audits":
            limit = int(params.get("limit", ["20"])[0])
            audit_id = params.get("audit_id", [None])[0]
            if audit_id:
                report = svc.get_audit_report(str(audit_id))
                if report is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Audit {audit_id} not found"})
                    return
                self._send_json(HTTPStatus.OK, report)
                return
            self._send_json(HTTPStatus.OK, {"audits": svc.list_audit_records(limit=limit)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Route not found: {path}"})

    def do_POST(self) -> None:
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        svc = self.server.service

        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON payload: {exc}"})
            return

        try:
            if path == "/api/turns/parse":
                resolved = svc.turn_parser.parse_payload(body)
                self._send_json(HTTPStatus.OK, resolved.to_dict())
                return

            if path == "/api/clearance/prune":
                principal = ClearancePrincipal(
                    dispatcher_id=str(body.get("dispatcher_id") or "OP-HTTP"),
                    region_code=str(body.get("dispatcher_region") or body.get("region_code") or ""),
                    clearance_tier=str(body.get("dispatcher_tier") or body.get("clearance_tier") or ""),
                )
                snap = svc.protocol_store.get_snapshot()
                pruned = svc.clearance_gate.prune_for_dispatcher(principal, snap)
                self._send_json(HTTPStatus.OK, pruned.to_dict())
                return

            if path == "/api/protocols/revisions":
                expected_ver = body.get("expected_version")
                rev = ProtocolRevision.from_dict(body)
                saved, edition, config_hash = svc.protocol_store.commit_revision(
                    rev,
                    expected_version=int(expected_ver) if expected_ver is not None else None,
                )
                self._send_json(
                    HTTPStatus.CREATED,
                    {"revision": saved.to_dict(), "edition": edition, "config_hash": config_hash},
                )
                return

            if path == "/api/protocols/revoke":
                rev, edition, config_hash = svc.protocol_store.revoke_revision(
                    clause_id=str(body["clause_id"]),
                    revision_id=str(body["revision_id"]),
                    expected_version=int(body["expected_version"]),
                    revoked_at=str(body["revoked_at"]),
                    superseded_by=str(body["superseded_by"]) if body.get("superseded_by") else None,
                    reason=str(body.get("reason") or ""),
                )
                self._send_json(
                    HTTPStatus.OK,
                    {"revision": rev.to_dict(), "edition": edition, "config_hash": config_hash},
                )
                return

            if path == "/api/protocols/acl":
                expected_ver = body.get("expected_version")
                rule = RegionalAclRule.from_dict(body)
                saved_rule, edition, config_hash = svc.protocol_store.commit_acl_rule(
                    rule,
                    expected_version=int(expected_ver) if expected_ver is not None else None,
                )
                self._send_json(
                    HTTPStatus.CREATED,
                    {"acl_rule": saved_rule.to_dict(), "edition": edition, "config_hash": config_hash},
                )
                return

            if path == "/api/compliance/query":
                req = CompliancePipelineRequest.from_dict(body)
                export_path: Path | None = None
                if body.get("export_json") and self.server.export_dir is not None:
                    export_path = self.server.export_dir / f"{req.session_id}.json"
                report = svc.execute_compliance_query(req, export_path=export_path)
                self._send_json(HTTPStatus.OK, report.to_dict())
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Route not found: {path}"})
        except (OptimisticLockError, EffectivePeriodOverlapError) as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {"error": str(exc), "error_type": type(exc).__name__},
            )
        except (ProtocolValidationError, KeyError, ValueError) as exc:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": str(exc), "error_type": type(exc).__name__},
            )


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: str | Path = "/tmp/grid_rag_sentinel.db",
    config_path: str | Path | None = None,
    seed_path: str | Path | None = DEFAULT_SEED_PATH,
    export_dir: str | Path | None = None,
) -> GridSentinelHttpServer:
    """Create a configured ThreadingHTTPServer bound to SQLite WAL storage."""
    cfg = load_runtime_config(config_path)
    storage_cfg = cfg.get("storage", {})
    db = ProtocolWalDatabase(
        db_path=db_path,
        busy_timeout_ms=int(storage_cfg.get("busy_timeout_ms", 5000)),
        max_lock_retries=int(storage_cfg.get("max_lock_retries", 5)),
        wal_synchronous=str(storage_cfg.get("wal_synchronous", "NORMAL")),
    )
    service = GridComplianceLogService(db=db, runtime_config=cfg)
    if seed_path is not None and Path(seed_path).is_file():
        service.protocol_store.seed_from_dataset(seed_path)
    exp = Path(export_dir) if export_dir else None
    return GridSentinelHttpServer((host, int(port)), service=service, export_dir=exp)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run grid_rag_sentinel HTTP API server.")
    parser.add_argument("--host", default=os.environ.get("GRID_RAG_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("GRID_RAG_PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("GRID_RAG_DB_PATH", "/tmp/grid_rag_sentinel.db"))
    parser.add_argument("--config", default=os.environ.get("GRID_RAG_CONFIG_PATH", None))
    parser.add_argument("--seed", default=str(DEFAULT_SEED_PATH))
    parser.add_argument("--export-dir", default=os.environ.get("GRID_RAG_EXPORT_DIR", None))
    args = parser.parse_args(argv)

    server = create_server(
        host=args.host,
        port=args.port,
        db_path=args.db,
        config_path=args.config,
        seed_path=args.seed if args.seed else None,
        export_dir=args.export_dir,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
