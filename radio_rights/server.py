"""HTTP JSON API for the radio listening-rights backend.

Run:
    python -m radio_rights.server --port 8000 --reset
"""
from __future__ import annotations

import json
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from .errors import ApiError
from .seed import seed_database
from .service import RadioService
from .util import normalize_territory

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "radio_rights.db"


class RadioHandler(BaseHTTPRequestHandler):
    service: RadioService | None = None
    server_version = "RadioRights/1.0"

    def log_message(self, fmt: str, *args) -> None:
        print(f"[http] {self.address_string()} - {fmt % args}")

    def _send_json(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, error: ApiError) -> None:
        self._send_json(error.status, {"error": {
            "code": error.code, "message": error.message, "details": error.details}})

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ApiError(400, "INVALID_JSON", f"request body is not valid JSON: {exc}")
        if not isinstance(data, dict):
            raise ApiError(400, "INVALID_BODY", "JSON body must be an object")
        return data

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        assert self.service is not None
        parsed = urlparse(self.path)
        path = unquote(parsed.path.rstrip("/") or "/")
        query = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
        try:
            if path == "/":
                self._send_json(200, {"service": "radio-rights-backend", "ready": True,
                                      "docs": "See README.md and radio_rights/demo.py",
                                      "key_endpoints": ["/api/health", "/api/catalog",
                                                        "/api/versions/preview", "/api/orders",
                                                        "/api/settlements",
                                                        "/api/merge/workspaces",
                                                        "/api/distribution/requests",
                                                        "/api/distribution/platforms",
                                                        "/api/distribution/rulings"]})
            elif path == "/api/health":
                self._send_json(200, self.service.health())
            elif path == "/api/catalog":
                self._send_json(200, self.service.catalog())
            elif path == "/api/teams":
                self._send_json(200, {"teams": self.service.catalog()["teams"]})
            elif path == "/api/shows":
                self._send_json(200, {"shows": self.service.list_shows()})
            elif path.startswith("/api/shows/") and path.endswith("/share-agreements"):
                show_id = path.split("/")[3]
                self._send_json(200, {"agreements": self.service.list_share_agreements(show_id)})
            elif path.startswith("/api/shows/"):
                show_id = path.split("/")[3]
                shows = [s for s in self.service.list_shows() if s["id"] == show_id]
                if not shows:
                    raise ApiError(404, "NOT_FOUND", f"show {show_id!r} not found")
                self._send_json(200, shows[0])
            elif path == "/api/licenses":
                self._send_json(200, {"licenses": self.service.list_licenses()})
            elif path.startswith("/api/licenses/"):
                license_id = path.split("/")[3]
                self._send_json(200, self.service.get_license(license_id))
            elif path == "/api/versions":
                self._send_json(200, {"versions": self.service.list_versions(query.get("show_id"))})
            elif path.startswith("/api/versions/") and path.endswith("/validate"):
                version_id = path.split("/")[3]
                territory = normalize_territory(query.get("territory", ""))
                report = self.service.preview_version(
                    version_id, territory, query.get("committed_expires_at"), query.get("as_of"))
                self._send_json(200 if report["ok"] else 422, report)
            elif path.startswith("/api/versions/"):
                version_id = path.split("/")[3]
                self._send_json(200, self.service.get_version(version_id))
            elif path == "/api/orders":
                self._send_json(200, {"orders": self.service.list_orders()})
            elif path.startswith("/api/orders/"):
                order_id = path.split("/")[3]
                self._send_json(200, self.service.get_order(order_id))
            elif path.startswith("/api/share-agreements/"):
                agreement_id = path.split("/")[3]
                self._send_json(200, self.service.get_share_agreement(agreement_id))
            elif path == "/api/settlements":
                self._send_json(200, {"bills": self.service.list_settlement_bills()})
            elif path.startswith("/api/settlements/"):
                bill_id = path.split("/")[3]
                self._send_json(200, self.service.get_settlement_bill(bill_id))
            elif path == "/api/distribution/platforms":
                live = query.get("live", "1") not in ("0", "false", "False")
                self._send_json(200, self.service.distribution.list_platforms(live=live))
            elif path == "/api/distribution/requests":
                self._send_json(200, self.service.distribution.list_requests())
            elif path.startswith("/api/distribution/requests/"):
                request_id = path.split("/")[4]
                self._send_json(200, self.service.distribution.get_request(request_id))
            elif path == "/api/distribution/rulings":
                self._send_json(200, self.service.distribution.list_rulings())
            elif path.startswith("/api/distribution/rulings/"):
                ruling_id = path.split("/")[4]
                self._send_json(200, self.service.distribution.get_ruling(ruling_id))
            elif path == "/api/merge/workspaces":
                self._send_json(200, {"workspaces": self.service.list_merge_workspaces(query.get("show_id"))})
            elif path.startswith("/api/merge/workspaces/"):
                workspace_id = path.split("/")[4]
                rest = path.split("/")[5:]
                if not rest:
                    self._send_json(200, self.service.get_merge_workspace(workspace_id))
                elif rest == ["drafts"]:
                    self._send_json(200, {"drafts": self.service.list_merge_drafts(workspace_id)})
                elif rest[0] == "drafts" and len(rest) == 2:
                    self._send_json(200, self.service.get_merge_draft(workspace_id, rest[1]))
                elif rest == ["proposals"]:
                    self._send_json(200, {"proposals": self.service.list_merge_proposals(workspace_id)})
                elif rest[0] == "proposals" and len(rest) == 2:
                    self._send_json(200, self.service.get_merge_proposal(workspace_id, rest[1]))
                elif rest == ["deliveries"]:
                    self._send_json(200, {"deliveries": self.service.list_merge_deliveries(workspace_id)})
                elif rest == ["delivery-status"]:
                    self._send_json(200, self.service.merge_delivery_status(workspace_id))
                else:
                    raise ApiError(404, "NOT_FOUND", f"unknown route {path}")
            else:
                raise ApiError(404, "NOT_FOUND", f"unknown route {path}")
        except ApiError as exc:
            self._send_error(exc)
        except ValueError as exc:
            self._send_json(400, {"error": {"code": "VALIDATION_ERROR", "message": str(exc)}})
        except Exception as exc:  # pragma: no cover - defensive HTTP boundary
            traceback.print_exc()
            self._send_json(500, {"error": {"code": "INTERNAL_ERROR", "message": str(exc)}})

    def do_POST(self) -> None:  # noqa: N802
        assert self.service is not None
        parsed = urlparse(self.path)
        path = unquote(parsed.path.rstrip("/") or "/")
        try:
            body = self._read_json()
            if path == "/api/versions/preview":
                territory = normalize_territory(body.get("territory"))
                report = self.service.preview(
                    body.get("version") or body, territory,
                    body.get("committed_expires_at"), body.get("as_of"))
                self._send_json(200 if report["ok"] else 422, report)
            elif path == "/api/versions":
                version = self.service.create_version(body)
                self._send_json(201, version)
            elif path.startswith("/api/shows/") and path.endswith("/versions"):
                show_id = path.split("/")[3]
                body["show_id"] = show_id
                version = self.service.create_version(body)
                self._send_json(201, version)
            elif path.startswith("/api/shows/") and path.endswith("/share-agreements"):
                show_id = path.split("/")[3]
                agreement = self.service.register_share_agreement(show_id, body)
                self._send_json(201, agreement)
            elif path == "/api/settlements/close":
                bill, created = self.service.close_settlement(body)
                self._send_json(201 if created else 200, bill)
            elif path.startswith("/api/versions/") and path.endswith("/validate"):
                version_id = path.split("/")[3]
                territory = normalize_territory(body.get("territory"))
                report = self.service.preview_version(
                    version_id, territory, body.get("committed_expires_at"), body.get("as_of"))
                self._send_json(200 if report["ok"] else 422, report)
            elif path == "/api/orders":
                order = self.service.create_order(body)
                self._send_json(201, order)
            elif path.startswith("/api/orders/") and path.endswith("/switch-version"):
                order_id = path.split("/")[3]
                order = self.service.switch_version(order_id, body)
                self._send_json(200, order)
            elif path.startswith("/api/orders/") and path.endswith("/stop"):
                order_id = path.split("/")[3]
                order = self.service.stop_order(order_id, body)
                self._send_json(200, order)
            elif path.startswith("/api/orders/") and path.endswith("/refund/process"):
                order_id = path.split("/")[3]
                order = self.service.process_refund(order_id, body)
                self._send_json(200, order)
            elif path.startswith("/api/licenses/") and path.endswith("/revoke"):
                license_id = path.split("/")[3]
                result = self.service.revoke_license(license_id, body)
                if result.get("license", {}).get("immediate_stop_ruling"):
                    # 撤销事务已提交；发行裁定追踪在独立状态边界上建立并推进，
                    # 合作方已执行的操作不会因任何回滚而撤销。
                    ruling = self.service.distribution.register_ruling_from_revocation(
                        license_id, body, result["license"])
                    result["distribution_ruling"] = self.service.distribution.advance_ruling(ruling["id"])
                self._send_json(200, result)
            elif path == "/api/distribution/platforms":
                platform = self.service.distribution.register_platform(body)
                self._send_json(201, platform)
            elif path == "/api/distribution/requests":
                request, created = self.service.distribution.submit_request(body)
                self._send_json(201 if created else 200, request)
            elif path == "/api/distribution/advance":
                self._send_json(200, self.service.distribution.advance_all())
            elif path == "/api/distribution/receipts":
                self._send_json(200, self.service.distribution.ingest_receipt(body))
            elif path == "/api/distribution/rulings":
                ruling = self.service.distribution.register_ruling(body)
                self._send_json(201, ruling)
            elif path.startswith("/api/distribution/requests/") and path.endswith("/advance"):
                request_id = path.split("/")[4]
                self._send_json(200, self.service.distribution.advance_request(request_id))
            elif path.startswith("/api/distribution/requests/") and path.endswith("/cancel"):
                request_id = path.split("/")[4]
                self._send_json(200, self.service.distribution.cancel_request(request_id, body))
            elif path.startswith("/api/distribution/rulings/") and path.endswith("/advance"):
                ruling_id = path.split("/")[4]
                self._send_json(200, self.service.distribution.advance_ruling(ruling_id))
            elif path == "/api/merge/workspaces":
                self._send_json(201, self.service.create_merge_workspace(body))
            elif path.startswith("/api/merge/workspaces/"):
                parts = path.split("/")
                workspace_id = parts[4]
                rest = parts[5:]
                if rest == ["proposals"]:
                    self._send_json(201, self.service.submit_merge_proposal(workspace_id, body))
                elif rest == ["delivery-plan"]:
                    self._send_json(200, self.service.plan_merge_delivery(workspace_id, body))
                elif rest == ["deliver"]:
                    self._send_json(201, self.service.deliver_merge_workspace(workspace_id, body))
                elif rest[0] == "proposals" and len(rest) == 3 and rest[2] == "approve":
                    self._send_json(200, self.service.approve_merge_proposal(workspace_id, rest[1], body))
                elif rest[0] == "proposals" and len(rest) == 3 and rest[2] == "withdraw":
                    self._send_json(200, self.service.withdraw_merge_proposal(workspace_id, rest[1], body))
                elif rest[0] == "proposals" and len(rest) == 3 and rest[2] == "merge":
                    self._send_json(200, self.service.merge_proposal(workspace_id, rest[1]))
                else:
                    raise ApiError(404, "NOT_FOUND", f"unknown route {path}")
            else:
                raise ApiError(404, "NOT_FOUND", f"unknown route {path}")
        except ApiError as exc:
            self._send_error(exc)
        except ValueError as exc:
            self._send_json(400, {"error": {"code": "VALIDATION_ERROR", "message": str(exc)}})
        except Exception as exc:  # pragma: no cover - defensive HTTP boundary
            traceback.print_exc()
            self._send_json(500, {"error": {"code": "INTERNAL_ERROR", "message": str(exc)}})


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="Radio listening-rights HTTP backend")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument("--reset", action="store_true", help="delete and reseed the database")
    parser.add_argument("--no-seed", action="store_true", help="do not seed an empty database")
    args = parser.parse_args()

    if args.reset or not args.no_seed:
        created = seed_database(args.db, reset=args.reset)
        print(f"database ready at {args.db} (seeded={created})")
    RadioHandler.service = RadioService(args.db)
    server = ThreadingHTTPServer((args.host, args.port), RadioHandler)
    server.daemon_threads = True
    print(f"Radio-rights API listening on http://{args.host}:{args.port}")
    print("Try: python -m radio_rights.demo --base-url http://127.0.0.1:%d" % args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
