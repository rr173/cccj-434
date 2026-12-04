import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from radio_rights.errors import ApiError
from radio_rights.seed import seed_database
from radio_rights.service import RadioService


def iso_days(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat().replace("+00:00", "Z")


ILLEGAL_PAYLOAD = {
    "id": "ver-test-illegal",
    "show_id": "show-night-corridor",
    "title": "test illegal mixed cut",
    "segments": [
        {"position": 1, "attribution": "开场：灯匣广播剧团；林夏。",
         "items": [{"clip_id": "clip-nc-open", "source_start_ms": 0, "source_end_ms": 45000}]},
        {"position": 2, "attribution": "混剪；灯匣广播剧团；林夏、周屿、叶岚。",
         "items": [
             {"clip_id": "clip-nc-talk-r1", "source_start_ms": 45000, "source_end_ms": 120000},
             {"clip_id": "clip-nc-star-overlap", "source_start_ms": 0, "source_end_ms": 25000},
         ]},
        {"position": 3, "attribution": "终局：灯匣广播剧团；沈述。",
         "items": [{"clip_id": "clip-nc-finale", "source_start_ms": 190000, "source_end_ms": 280000}]},
    ],
}


class RadioRightsServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "test-radio.db"
        seed_database(self.db, reset=True)
        self.service = RadioService(self.db)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def create_order(self, order_id: str, *, territory: str = "CN",
                     version_id: str = "ver-nc-original", buyer: str | None = None,
                     days: int = 365, price: int = 12000) -> dict:
        return self.service.create_order({
            "id": order_id,
            "show_id": "show-night-corridor" if version_id != "ver-ruling-v1" else "show-ruling-case",
            "version_id": version_id,
            "territory": territory,
            "buyer_name": buyer or f"buyer-{order_id}",
            "committed_expires_at": iso_days(days),
            "price_cents": price,
            "currency": "CNY",
        })

    def test_preview_explains_territory_overlap_and_missing_round(self) -> None:
        report = self.service.preview(ILLEGAL_PAYLOAD, "US")
        self.assertFalse(report["ok"])
        codes = {v["code"] for v in report["violations"]}
        self.assertIn("TERRITORY_NOT_LICENSED", codes)
        self.assertIn("REQUIRED_SCENE_INTERVAL_NOT_COVERED", codes)
        star_group = report["segments"][1]["items"][1]
        self.assertEqual("clip-nc-star-overlap", star_group["clip_id"])
        self.assertEqual([], star_group["usable_license_ids"])
        self.assertTrue(any(d["code"] == "TERRITORY_NOT_LICENSED" for d in star_group["diagnostics"]))

    def test_multiple_regions_and_capacity_rejection(self) -> None:
        cn = self.create_order("T-CN", territory="CN")
        hk = self.create_order("T-HK", territory="HK", buyer="HK buyer")
        jp = self.create_order("T-JP", territory="JP", version_id="ver-nc-jp-original", buyer="JP buyer")
        self.assertEqual("active", cn["status"])
        self.assertEqual("active", hk["status"])
        self.assertEqual("ver-nc-jp-original", jp["version_id"])

        with self.assertRaises(ApiError) as ctx:
            self.create_order("T-TW-FULL", territory="TW", buyer="TW buyer")
        self.assertEqual(409, ctx.exception.status)
        self.assertEqual("LICENSE_CAPACITY_EXCEEDED", ctx.exception.code)

        slots = {s["license_id"]: s for s in cn["license_slots"] if s["state"] == "held"}
        self.assertIn("lic-nc-cn-core", slots)
        self.assertIn("lic-nc-cn-finale", slots)

    def test_switch_retains_slot_and_competing_switch_fails(self) -> None:
        self.create_order("T-CN-SW")
        self.create_order("T-HK-SW", territory="HK", buyer="HK switch buyer")

        switched = self.service.switch_version("T-CN-SW", {"version_id": "ver-nc-replaced-r2"})
        self.assertEqual("ver-nc-replaced-r2", switched["version_id"])
        event_detail = switched["events"][-1]["detail"]
        self.assertIn("lic-nc-cn-core", event_detail["retained_license_ids"])
        self.assertIn("lic-nc-cn-finale", event_detail["retained_license_ids"])
        self.assertIn("lic-nc-echo-cn-r2", event_detail["reserved_license_ids"])

        with self.assertRaises(ApiError) as ctx:
            self.service.switch_version("T-HK-SW", {"version_id": "ver-nc-replaced-r2"})
        self.assertEqual(409, ctx.exception.status)
        self.assertEqual("LICENSE_CAPACITY_EXCEEDED", ctx.exception.code)

        hk = self.service.get_order("T-HK-SW")
        self.assertEqual("ver-nc-original", hk["version_id"])
        held_licenses = {s["license_id"] for s in hk["license_slots"] if s["state"] == "held"}
        self.assertEqual({"lic-nc-cn-core", "lic-nc-cn-finale"}, held_licenses)
        self.assertFalse(any(s["license_id"] == "lic-nc-echo-cn-r2" for s in hk["license_slots"]))

    def test_concurrent_orders_atomic_capacity(self) -> None:
        expiry = iso_days(365)

        def create_one(index: int):
            try:
                order = self.service.create_order({
                    "id": f"CONC-{index}",
                    "show_id": "show-night-corridor",
                    "version_id": "ver-nc-original",
                    "territory": "CN",
                    "buyer_name": f"concurrent-buyer-{index}",
                    "committed_expires_at": expiry,
                    "price_cents": 1000,
                })
                return ("ok", order["id"])
            except ApiError as exc:
                return ("error", exc.code)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(create_one, range(4)))
        successes = [r for r in results if r[0] == "ok"]
        conflicts = [r for r in results if r == ("error", "LICENSE_CAPACITY_EXCEEDED")]
        self.assertEqual(2, len(successes), results)
        self.assertEqual(2, len(conflicts), results)

        counts = {
            license_id: sum(1 for order_id in [r[1] for r in successes]
                            for slot in self.service.get_order(order_id)["license_slots"]
                            if slot["license_id"] == license_id and slot["state"] == "held")
            for license_id in ("lic-nc-cn-core", "lic-nc-cn-finale")
        }
        self.assertEqual({"lic-nc-cn-core": 2, "lic-nc-cn-finale": 2}, counts)

    def test_immediate_revocation_switch_stop_refund_and_restart(self) -> None:
        self.service.create_order({
            "id": "RULING-SW", "show_id": "show-ruling-case",
            "version_id": "ver-ruling-v1", "territory": "CN",
            "buyer_name": "ruling switch", "committed_expires_at": iso_days(45),
            "price_cents": 6000})
        self.service.create_order({
            "id": "RULING-STOP", "show_id": "show-ruling-case",
            "version_id": "ver-ruling-v1", "territory": "CN",
            "buyer_name": "ruling stop", "committed_expires_at": iso_days(45),
            "price_cents": 6000})

        result = self.service.revoke_license("lic-ruling-cn", {
            "reason": "formal immediate stop ruling",
            "immediate_stop_ruling": True,
            "ruling_reference": "RULING-TEST-1",
        })
        self.assertTrue(result["license"]["immediate_stop_ruling"])
        self.assertEqual(2, len(result["affected_orders"]))

        old_report = self.service.preview_version("ver-ruling-v1", "CN", expires_at=iso_days(45))
        self.assertFalse(old_report["ok"])
        self.assertIn("LICENSE_REVOKED", {v["code"] for v in old_report["violations"]})

        switched = self.service.switch_version("RULING-SW", {"version_id": "ver-ruling-repl"})
        self.assertEqual("ver-ruling-repl", switched["version_id"])
        held = {s["license_id"] for s in switched["license_slots"] if s["state"] == "held"}
        self.assertEqual({"lic-ruling-repl-cn"}, held)

        stopped = self.service.stop_order("RULING-STOP", {"reason": "stop under ruling"})
        self.assertEqual("stopped", stopped["status"])
        self.assertEqual("due", stopped["refund"]["status"])
        self.assertGreater(stopped["refund"]["remaining_days"], 0)
        self.assertGreater(stopped["refund"]["amount_cents"], 0)
        processed = self.service.process_refund("RULING-STOP", {"reference": "REF-TEST"})
        self.assertEqual("processed", processed["refund"]["status"])

        reopened = RadioService(self.db)
        persisted = reopened.get_order("RULING-STOP")
        self.assertEqual("processed", persisted["refund"]["status"])
        self.assertEqual(stopped["refund"]["amount_cents"], persisted["refund"]["amount_cents"])
        revoked = reopened.get_license("lic-ruling-cn")
        self.assertEqual("revoked", revoked["status"])
        self.assertTrue(revoked["immediate_stop_ruling"])

    def test_ordinary_revocation_grandfathers_existing_order_but_blocks_new(self) -> None:
        self.service.create_order({
            "id": "ORDINARY-EXISTING", "show_id": "show-ruling-case",
            "version_id": "ver-ruling-v1", "territory": "CN",
            "buyer_name": "ordinary existing", "committed_expires_at": iso_days(90),
            "price_cents": 1000,
        })
        self.service.revoke_license("lic-ruling-cn", {
            "reason": "ordinary license withdrawal, no immediate ruling",
            "immediate_stop_ruling": False,
        })
        existing = self.service.get_order("ORDINARY-EXISTING")
        self.assertEqual("active", existing["status"])
        self.assertEqual("ver-ruling-v1", existing["version_id"])
        self.assertTrue(any(s["license_id"] == "lic-ruling-cn" and s["state"] == "held"
                            for s in existing["license_slots"]))

        with self.assertRaises(ApiError) as ctx:
            self.service.create_order({
                "id": "ORDINARY-NEW-BLOCKED", "show_id": "show-ruling-case",
                "version_id": "ver-ruling-v1", "territory": "CN",
                "buyer_name": "ordinary new", "committed_expires_at": iso_days(90),
                "price_cents": 1000,
            })
        self.assertEqual(422, ctx.exception.status)
        self.assertEqual("RIGHTS_VIOLATION", ctx.exception.code)


if __name__ == "__main__":
    unittest.main(verbosity=2)
