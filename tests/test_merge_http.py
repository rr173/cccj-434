"""HTTP end-to-end tests for the merge workspace endpoints."""
from __future__ import annotations

import json
import threading
import unittest
import urllib.request
import urllib.error
from http.server import ThreadingHTTPServer
import tempfile

from radio_rights.seed import seed_database
from radio_rights.server import RadioHandler
from radio_rights.service import RadioService

DEADLINE = "2027-12-04T12:00:00Z"


class MergeHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="merge-http-")
        cls.db = f"{cls.tmp}/radio.db"
        seed_database(cls.db, reset=True)
        RadioHandler.service = RadioService(cls.db)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), RadioHandler)
        cls.server.daemon_threads = True
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def call(self, method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_full_http_flow(self):
        status, ws = self.call("POST", "/api/merge/workspaces", {
            "id": "ws-http", "show_id": "show-night-corridor",
            "base_version_id": "ver-nc-original"})
        self.assertEqual(status, 201, ws)
        self.assertEqual(ws["current_version_no"], 1)

        status, draft = self.call("GET", "/api/merge/workspaces/ws-http/drafts/1")
        self.assertEqual(status, 200)
        self.assertEqual(draft["duration_ms"], 280000)

        status, proposal = self.call("POST", "/api/merge/workspaces/ws-http/proposals", {
            "id": "P-HTTP-1", "base_draft": 1,
            "ranges": [{
                "start_ms": 120000, "end_ms": 190000, "action": "replace",
                "attribution": "第二轮替录；登记号 REG-REPL-NC-S2R2-001；署名：回声实验室；出演：何听。",
                "pieces": [{"clip_id": "clip-nc-repl-talk2",
                            "source_start_ms": 0, "source_end_ms": 70000}]}]})
        self.assertEqual(status, 201, proposal)
        self.assertFalse(proposal["signed_off"])

        status, err = self.call("POST", "/api/merge/workspaces/ws-http/proposals/P-HTTP-1/merge")
        self.assertEqual(status, 409, err)
        self.assertEqual(err["error"]["code"], "MERGE_SIGNOFF_REQUIRED")

        status, approved = self.call("POST",
                                     "/api/merge/workspaces/ws-http/proposals/P-HTTP-1/approve",
                                     {"reviewer": "reviewer-http"})
        self.assertEqual(status, 200)
        self.assertTrue(approved["signed_off"])

        status, merged = self.call("POST",
                                   "/api/merge/workspaces/ws-http/proposals/P-HTTP-1/merge")
        self.assertEqual(status, 200, merged)
        self.assertEqual(merged["draft"]["version_no"], 2)

        status, status_body = self.call("GET", "/api/merge/workspaces/ws-http/delivery-status")
        self.assertEqual(status, 200)
        self.assertTrue(status_body["deliverable"])
        self.assertEqual(status_body["provenance"][2]["origin_proposal_ids"], ["P-HTTP-1"])

        status, delivery = self.call("POST", "/api/merge/workspaces/ws-http/deliver", {
            "expected_draft": 2, "territory": "CN", "rights_deadline": DEADLINE})
        self.assertEqual(status, 201, delivery)
        version_id = delivery["delivery"]["version_id"]

        # The delivered version is immediately usable by the existing order API.
        status, order = self.call("POST", "/api/orders", {
            "id": "ORD-HTTP-MERGE", "show_id": "show-night-corridor",
            "version_id": version_id, "territory": "CN",
            "buyer_name": "HTTP 合稿买家", "committed_expires_at": DEADLINE,
            "price_cents": 9900})
        self.assertEqual(status, 201, order)

        # Withdraw sign-off, delivery blocked, and the query names the missing proposal.
        self.call("POST", "/api/merge/workspaces/ws-http/proposals/P-HTTP-1/withdraw",
                  {"reviewer": "reviewer-http"})
        status, blocked = self.call("POST", "/api/merge/workspaces/ws-http/deliver", {
            "expected_draft": 2, "territory": "CN", "rights_deadline": DEADLINE})
        self.assertEqual(status, 409, blocked)
        self.assertEqual(blocked["error"]["code"], "DELIVERY_BLOCKED")
        self.assertEqual(blocked["error"]["details"]["missing_signoffs"][0]["proposal_id"],
                         "P-HTTP-1")

        # Stale expected draft.
        status, stale = self.call("POST", "/api/merge/workspaces/ws-http/deliver", {
            "expected_draft": 1, "territory": "CN", "rights_deadline": DEADLINE})
        self.assertEqual(status, 409)
        self.assertEqual(stale["error"]["code"], "STALE_DRAFT")

    def test_http_conflict_and_404(self):
        self.call("POST", "/api/merge/workspaces", {
            "id": "ws-http-2", "show_id": "show-night-corridor",
            "base_version_id": "ver-nc-original"})
        self.call("POST", "/api/merge/workspaces/ws-http-2/proposals", {
            "id": "OLDP", "base_draft": 1,
            "ranges": [{"start_ms": 120000, "end_ms": 190000, "action": "delete"}]})
        self.call("POST", "/api/merge/workspaces/ws-http-2/proposals", {
            "id": "NEWP", "base_draft": 1,
            "ranges": [{"start_ms": 120000, "end_ms": 190000, "action": "replace",
                        "attribution": "替录；署名：回声实验室",
                        "pieces": [{"clip_id": "clip-nc-repl-talk2",
                                    "source_start_ms": 0, "source_end_ms": 70000}]}]})
        self.call("POST", "/api/merge/workspaces/ws-http-2/proposals/OLDP/approve",
                  {"reviewer": "r"})
        self.call("POST", "/api/merge/workspaces/ws-http-2/proposals/NEWP/approve",
                  {"reviewer": "r"})
        self.call("POST", "/api/merge/workspaces/ws-http-2/proposals/NEWP/merge")
        status, err = self.call("POST", "/api/merge/workspaces/ws-http-2/proposals/OLDP/merge")
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "MERGE_CONFLICT")
        self.assertEqual(err["error"]["details"]["conflicting_proposal_ids"], ["NEWP"])

        status, body = self.call("GET", "/api/merge/workspaces/nope")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
