"""Unit and integration tests for the inquiry_receipt subsystem (建陶询单回执)."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from ceramic_tile_query.inquiry_receipt import (
    BANNED,
    GAP_AWAIT_RULE,
    GAP_CONTINUE,
    GATE_PASS,
    InquiryCandidateSpec,
    InquiryReceiptService,
    WetZoneRuleRecord,
)
from ceramic_tile_query.pipeline import CeramicQueryPipeline
from ceramic_tile_query.server import create_http_server


def make_record(
    record_id: str,
    zone: str = "SHOWER_FLOOR",
    min_din: str = "R11",
    min_barefoot: str = "B",
    max_absorption: float = 0.5,
    effective_from: str = "2026-01-01",
    effective_to: str = "2027-01-01",
    registered_at: str = "2025-12-18",
    priority: int = 100,
) -> WetZoneRuleRecord:
    return WetZoneRuleRecord(
        record_id=record_id,
        zone=zone,
        min_din_grade=min_din,
        min_barefoot=min_barefoot,
        max_absorption_pct=max_absorption,
        effective_from=effective_from,
        effective_to=effective_to,
        registered_at=registered_at,
        priority=priority,
    )


def make_candidate(
    sku_id: str,
    zone: str = "SHOWER_FLOOR",
    din: str = "R11",
    barefoot: str = "B",
    pct: float | None = 0.3,
    band: str = "BIa",
    verified_on: str | None = "2026-08-15",
    fit: float = 0.5,
) -> InquiryCandidateSpec:
    return InquiryCandidateSpec(
        sku_id=sku_id,
        name=f"候选砖-{sku_id}",
        zone=zone,
        din_grade=din,
        barefoot_grade=barefoot,
        absorption_pct=pct,
        iso_absorption_band=band,
        verified_on=verified_on,
        evidence_ref=f"LAB-{sku_id}" if verified_on else None,
        fit_score=fit,
    )


def build_service(*records: WetZoneRuleRecord) -> InquiryReceiptService:
    service = InquiryReceiptService()
    service.seed_rule_records(records)
    return service


class TestInquiryReceiptGateSlots(unittest.TestCase):
    """回执推荐名额只给过门禁的砖：俗称再贴合也不能挤掉合规砖。"""

    def test_slots_reserved_for_gate_passing_tiles(self) -> None:
        service = build_service(make_record("WZ-SHOWER-2026"))
        candidates = [
            make_candidate("SK-BANNED-HIFIT", din="R9", barefoot="NONE", pct=0.2, fit=0.99),
            make_candidate("SK-OK-1", din="R11", pct=0.3, fit=0.60),
            make_candidate("SK-OK-2", din="R12", pct=0.4, fit=0.55),
            make_candidate("SK-OK-3", din="R11", pct=0.45, fit=0.50),
        ]
        receipt = service.issue_receipt(
            "INQ-SLOT-1", "SHOWER_FLOOR", "2026-12-20", candidates, slot_limit=2, knowledge_at="2026-12-20"
        )
        self.assertEqual(receipt.rule_state, "ACTIVE_RULE")
        self.assertEqual([s.sku_id for s in receipt.slots], ["SK-OK-1", "SK-OK-2"])
        self.assertEqual(receipt.unfilled_slots, 0)
        banned_skus = {d.sku_id for d in receipt.banned_candidates}
        self.assertEqual(banned_skus, {"SK-BANNED-HIFIT"})
        self.assertNotIn("SK-BANNED-HIFIT", {s.sku_id for s in receipt.slots})
        ban = receipt.banned_candidates[0]
        self.assertEqual(ban.reason_code, "ACTIVE_RULE_VIOLATION")
        self.assertTrue(any("LOW_SLIP_RATING_BANNED" in c for c in ban.violated_clauses))

        # 名额多于过门禁砖时留空，禁代砖不得回填；且已签发禁代单跨询单继续拦截
        receipt2 = service.issue_receipt(
            "INQ-SLOT-2", "SHOWER_FLOOR", "2026-12-20", candidates, slot_limit=4, knowledge_at="2026-12-20"
        )
        self.assertEqual(len(receipt2.slots), 3)
        self.assertEqual(receipt2.unfilled_slots, 1)
        self.assertNotIn("SK-BANNED-HIFIT", {s.sku_id for s in receipt2.slots})
        persisted = {d.sku_id: d for d in receipt2.banned_candidates}
        self.assertEqual(persisted["SK-BANNED-HIFIT"].reason_code, "BAN_ENFORCED_PENDING_EVIDENCE")
        self.assertEqual(
            persisted["SK-BANNED-HIFIT"].ban_order_id, ban.ban_order_id
        )


class TestCrossYearRuleGap(unittest.TestCase):
    """跨年规则断档：去年验过且过旧规的砖可继续推荐，其余等新规。"""

    def test_gap_continue_vs_await_new_rule(self) -> None:
        service = build_service(make_record("WZ-SHOWER-2026"))
        candidates = [
            make_candidate("SK-VERIFIED-PASS", din="R11", pct=0.3, verified_on="2026-08-15", fit=0.9),
            make_candidate("SK-VERIFIED-FAIL", din="R9", barefoot="NONE", pct=0.2, verified_on="2026-08-15", fit=0.8),
            make_candidate("SK-UNVERIFIED", din="R11", pct=0.3, verified_on=None, fit=0.7),
            make_candidate("SK-STALE-VERIFIED", din="R11", pct=0.3, verified_on="2025-08-15", fit=0.6),
        ]
        receipt = service.issue_receipt(
            "INQ-GAP-1", "SHOWER_FLOOR", "2027-01-10", candidates, slot_limit=3, knowledge_at="2027-01-10"
        )
        self.assertEqual(receipt.rule_state, "CROSS_YEAR_GAP")
        self.assertEqual(receipt.grandfather_record_id, "WZ-SHOWER-2026")
        self.assertIsNone(receipt.applied_record_id)

        self.assertEqual([s.sku_id for s in receipt.slots], ["SK-VERIFIED-PASS"])
        self.assertEqual(receipt.slots[0].disposition, GAP_CONTINUE)
        self.assertEqual(receipt.slots[0].applied_record_id, "WZ-SHOWER-2026")
        self.assertTrue(all(s.purchasable for s in receipt.slots))

        held = {d.sku_id: d for d in receipt.held_candidates}
        self.assertEqual(
            set(held), {"SK-VERIFIED-FAIL", "SK-UNVERIFIED", "SK-STALE-VERIFIED"}
        )
        for disp in held.values():
            self.assertEqual(disp.disposition, GAP_AWAIT_RULE)
            self.assertEqual(disp.reason_code, "GAP_AWAIT_NEW_RULE")
        self.assertEqual(receipt.banned_candidates, ())

    def test_gap_resolves_when_new_rule_registered(self) -> None:
        service = build_service(make_record("WZ-SHOWER-2026"))
        candidates = [
            make_candidate("SK-VERIFIED-PASS", din="R11", pct=0.3, verified_on="2026-08-15", fit=0.9),
            make_candidate("SK-UNVERIFIED", din="R11", pct=0.3, verified_on=None, fit=0.8),
        ]
        service.issue_receipt(
            "INQ-GAP-2", "SHOWER_FLOOR", "2027-01-10", candidates, slot_limit=2, knowledge_at="2027-01-10"
        )
        service.register_rule_record(
            make_record(
                "WZ-SHOWER-2027",
                effective_from="2027-01-01",
                effective_to="2028-01-01",
                registered_at="2027-01-20",
            ),
            record_audit=False,
        )
        report = service.re_review("INQ-GAP-2", knowledge_at="2027-01-21")
        self.assertEqual(report.receipt.rule_state, "ACTIVE_RULE")
        self.assertEqual(report.receipt.applied_record_id, "WZ-SHOWER-2027")
        slot_skus = {s.sku_id for s in report.receipt.slots}
        self.assertEqual(slot_skus, {"SK-VERIFIED-PASS", "SK-UNVERIFIED"})
        self.assertEqual(report.receipt.held_candidates, ())


class TestLateArrivingRuleRecord(unittest.TestCase):
    """晚到的新规记录一旦覆盖原询单日期，复核不能沿用旧规放行。"""

    def test_late_record_supersedes_old_rule_at_re_review(self) -> None:
        service = build_service(
            make_record(
                "WZ-KITCHEN-2026",
                zone="KITCHEN_WET",
                min_barefoot="NONE",
                max_absorption=3.0,
                priority=90,
            )
        )
        candidates = [
            make_candidate(
                "SK-KITCHEN-295",
                zone="KITCHEN_WET",
                din="R11",
                barefoot="NONE",
                pct=2.95,
                band="BIb",
                verified_on="2026-09-01",
                fit=0.9,
            )
        ]
        receipt = service.issue_receipt(
            "INQ-LATE-1", "KITCHEN_WET", "2026-12-20", candidates, slot_limit=2, knowledge_at="2026-12-20"
        )
        self.assertEqual(receipt.applied_record_id, "WZ-KITCHEN-2026")
        self.assertEqual([s.sku_id for s in receipt.slots], ["SK-KITCHEN-295"])

        # 新规记录晚到：2027-01-05 才登记，却追溯覆盖原询单日期 2026-12-20
        service.register_rule_record(
            make_record(
                "WZ-KITCHEN-2026-A2",
                zone="KITCHEN_WET",
                min_barefoot="NONE",
                max_absorption=0.5,
                effective_from="2026-07-01",
                effective_to="2027-01-01",
                registered_at="2027-01-05",
                priority=95,
            ),
            record_audit=False,
        )
        report = service.re_review("INQ-LATE-1", knowledge_at="2027-01-06")
        self.assertTrue(report.superseded_record)
        self.assertIn("WZ-KITCHEN-2026-A2", report.late_arriving_record_ids)
        self.assertEqual(report.receipt.applied_record_id, "WZ-KITCHEN-2026-A2")
        # 复核不得沿用旧规放行：2.95% 超过新规 0.5% 上限，签发禁代单
        self.assertEqual(report.receipt.slots, ())
        banned = {d.sku_id: d for d in report.receipt.banned_candidates}
        self.assertIn("SK-KITCHEN-295", banned)
        self.assertEqual(banned["SK-KITCHEN-295"].disposition, BANNED)
        self.assertTrue(
            any("HIGH_POROSITY_BANNED" in c for c in banned["SK-KITCHEN-295"].violated_clauses)
        )
        self.assertTrue(service.ban_ledger.is_blocked("SK-KITCHEN-295", "KITCHEN_WET"))
        self.assertEqual(len(report.newly_enforced_ban_ids), 1)

    def test_re_review_without_late_record_keeps_old_pass(self) -> None:
        service = build_service(make_record("WZ-SHOWER-2026"))
        candidates = [make_candidate("SK-OK", din="R11", pct=0.3, fit=0.9)]
        service.issue_receipt(
            "INQ-LATE-2", "SHOWER_FLOOR", "2026-12-20", candidates, slot_limit=1, knowledge_at="2026-12-20"
        )
        report = service.re_review("INQ-LATE-2", knowledge_at="2026-12-21")
        self.assertFalse(report.superseded_record)
        self.assertEqual(report.late_arriving_record_ids, ())
        self.assertEqual([s.sku_id for s in report.receipt.slots], ["SK-OK"])

    def test_re_review_unknown_inquiry_raises(self) -> None:
        service = build_service(make_record("WZ-SHOWER-2026"))
        with self.assertRaises(KeyError):
            service.re_review("INQ-NOPE", knowledge_at="2026-12-21")


class TestBanPersistenceUnderWithdrawal(unittest.TestCase):
    """撤回灰度规则与复核并发时，已签发禁代单照常拦住原砖，直到补证复核通过。"""

    def test_withdrawal_concurrent_re_review_ban_persists_until_evidence(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pipeline = CeramicQueryPipeline(runtime_dir=tmp.name)
        service = pipeline.receipt_service

        candidates = [
            make_candidate("SK-R9-BAD", din="R9", barefoot="NONE", pct=0.2, fit=0.95),
            make_candidate("SK-R11-OK", din="R11", pct=0.3, fit=0.60),
        ]
        receipt = service.issue_receipt(
            "INQ-CONC-1",
            "SHOWER_FLOOR",
            "2026-12-20",
            candidates,
            slot_limit=2,
            knowledge_at="2026-12-20",
            edition_id="ed-2026-12-canary",
            config_hash="withdrawal-test",
        )
        self.assertEqual({d.sku_id for d in receipt.banned_candidates}, {"SK-R9-BAD"})
        self.assertTrue(service.ban_ledger.is_blocked("SK-R9-BAD", "SHOWER_FLOOR"))

        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def withdraw_canary_rule() -> None:
            try:
                barrier.wait(timeout=5.0)
                pipeline.rollout_service.rollback(
                    target_baseline_id="ed-2026-11-stable", reason="test_gray_rule_withdrawal"
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        review_reports: list[dict] = []

        def concurrent_re_review() -> None:
            try:
                barrier.wait(timeout=5.0)
                review_reports.append(
                    service.re_review("INQ-CONC-1", knowledge_at="2026-12-21").to_dict()
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t_withdraw = threading.Thread(target=withdraw_canary_rule)
        t_review = threading.Thread(target=concurrent_re_review)
        t_withdraw.start()
        t_review.start()
        t_withdraw.join(timeout=15.0)
        t_review.join(timeout=15.0)
        self.assertEqual(errors, [])
        self.assertEqual(len(review_reports), 1)

        # 灰度规则已撤回，禁代单照常拦截原砖
        self.assertTrue(service.ban_ledger.is_blocked("SK-R9-BAD", "SHOWER_FLOOR"))
        banned = {d["sku_id"]: d for d in review_reports[0]["receipt"]["banned_candidates"]}
        self.assertEqual(banned["SK-R9-BAD"]["reason_code"], "BAN_ENFORCED_PENDING_EVIDENCE")
        self.assertNotIn("SK-R9-BAD", {s["sku_id"] for s in review_reports[0]["receipt"]["slots"]})
        self.assertIn("SK-R11-OK", {s["sku_id"] for s in review_reports[0]["receipt"]["slots"]})

        # 无补证的再次复核依旧拦截
        report_no_evidence = service.re_review("INQ-CONC-1", knowledge_at="2026-12-22")
        self.assertEqual(report_no_evidence.lifted_ban_order_ids, ())
        self.assertTrue(service.ban_ledger.is_blocked("SK-R9-BAD", "SHOWER_FLOOR"))

        # 补证复核通过后才放行
        report_lifted = service.re_review(
            "INQ-CONC-1",
            supplementary_evidence=[
                {
                    "sku_id": "SK-R9-BAD",
                    "din_grade": "R11",
                    "barefoot_grade": "B",
                    "absorption_pct": 0.3,
                    "iso_absorption_band": "BIa",
                    "verified_on": "2026-12-28",
                    "evidence_ref": "LAB-RETEST-2026-1228",
                }
            ],
            knowledge_at="2026-12-28",
        )
        self.assertEqual(len(report_lifted.lifted_ban_order_ids), 1)
        self.assertFalse(service.ban_ledger.is_blocked("SK-R9-BAD", "SHOWER_FLOOR"))
        lifted_disp = {d.sku_id: d for d in report_lifted.receipt.dispositions}["SK-R9-BAD"]
        self.assertEqual(lifted_disp.disposition, GATE_PASS)
        self.assertEqual(lifted_disp.reason_code, "BAN_LIFTED_SUPPLEMENTARY_EVIDENCE")
        self.assertIn("SK-R9-BAD", {s.sku_id for s in report_lifted.receipt.slots})

        verification = pipeline.audit_service.verify_chain()
        self.assertTrue(verification.chain_valid)
        self.assertTrue(verification.conservation_ok)


class TestPipelineInquiryReceipt(unittest.TestCase):
    """端到端：询单回执给出可直接采购的湿区选砖结果。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.pipeline = CeramicQueryPipeline(runtime_dir=self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_pipeline_issues_purchasable_receipt(self) -> None:
        res = self.pipeline.issue_inquiry_receipt(
            raw_query="莱姆石止滑砖 吸水率0.3% R11 铺淋浴房地面",
            inquiry_id="INQ-E2E-1",
            foreman_id="FM-E2E",
            zone_hint="SHOWER_FLOOR",
            inquiry_date="2026-12-20",
            slot_limit=3,
            knowledge_at="2026-12-20",
        )
        receipt = res["receipt"]
        self.assertEqual(receipt["rule_state"], "ACTIVE_RULE")
        self.assertEqual(receipt["applied_record_id"], "WZ-SHOWER-2026")
        self.assertGreaterEqual(len(receipt["slots"]), 1)
        self.assertLessEqual(len(receipt["slots"]), 3)
        self.assertTrue(all(s["purchasable"] for s in receipt["slots"]))
        self.assertIn("TILE-LM-R11-01", {s["sku_id"] for s in receipt["slots"]})
        slot_skus = {s["sku_id"] for s in receipt["slots"]}
        banned_skus = {b["sku_id"] for b in receipt["banned_candidates"]}
        held_skus = {h["sku_id"] for h in receipt["held_candidates"]}
        self.assertFalse(slot_skus & banned_skus)
        self.assertFalse(slot_skus & held_skus)
        self.assertEqual(receipt["unfilled_slots"], 3 - len(receipt["slots"]))

        verification = self.pipeline.audit_service.verify_chain()
        self.assertTrue(verification.chain_valid)
        self.assertTrue(verification.conservation_ok)
        inquiry_entries = self.pipeline.audit_service.list_entries(event_type="INQUIRY_RECEIPT")
        self.assertGreaterEqual(len(inquiry_entries), 1)
        self.assertEqual(inquiry_entries[0].verdict, "RECEIPT_ISSUED")

    def test_pipeline_cross_year_gap_receipt(self) -> None:
        res = self.pipeline.issue_inquiry_receipt(
            raw_query="红缸砖后厨防滑 吸水率1.2% R12 厨房湿区地面",
            inquiry_id="INQ-E2E-GAP",
            foreman_id="FM-E2E",
            zone_hint="KITCHEN_WET",
            inquiry_date="2027-01-15",
            slot_limit=3,
            knowledge_at="2027-01-15",
        )
        receipt = res["receipt"]
        self.assertEqual(receipt["rule_state"], "CROSS_YEAR_GAP")
        self.assertEqual(receipt["grandfather_record_id"], "WZ-KITCHEN-2026")
        for slot in receipt["slots"]:
            self.assertEqual(slot["disposition"], "GAP_CONTINUE")
            self.assertEqual(slot["applied_record_id"], "WZ-KITCHEN-2026")
        held = {h["sku_id"]: h for h in receipt["held_candidates"]}
        # TILE-CK-R12-07 无去年核验资料，必须等新规，不得占用推荐名额
        self.assertIn("TILE-CK-R12-07", held)
        self.assertEqual(held["TILE-CK-R12-07"]["reason_code"], "GAP_AWAIT_NEW_RULE")
        self.assertNotIn("TILE-CK-R12-07", {s["sku_id"] for s in receipt["slots"]})


class TestHttpInquiryEndpoints(unittest.TestCase):
    """HTTP API：回执签发、晚到新规登记与复核。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.server = create_http_server(host="127.0.0.1", port=0, runtime_dir=self.tmp.name)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)
        self.tmp.cleanup()

    def _post(self, path: str, payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_receipt_register_and_re_review_flow(self) -> None:
        status, body = self._post(
            "/api/v1/ceramic/inquiry/receipt",
            {
                "raw_query": "莱姆石止滑砖 吸水率0.3% R11 铺淋浴房地面",
                "inquiry_id": "INQ-HTTP-1",
                "zone_hint": "SHOWER_FLOOR",
                "inquiry_date": "2026-12-20",
                "knowledge_at": "2026-12-20",
                "slot_limit": 2,
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["receipt"]["rule_state"], "ACTIVE_RULE")
        self.assertGreaterEqual(len(body["receipt"]["slots"]), 1)

        status, body = self._post(
            "/api/v1/ceramic/inquiry/rules/register",
            {
                "record": {
                    "record_id": "WZ-SHOWER-2026-A2",
                    "zone": "SHOWER_FLOOR",
                    "min_din_grade": "R12",
                    "min_barefoot": "B",
                    "max_absorption_pct": 0.5,
                    "effective_from": "2026-06-01",
                    "effective_to": "2027-01-01",
                    "registered_at": "2027-01-05",
                    "priority": 120,
                }
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["is_new_record"])

        status, body = self._post(
            "/api/v1/ceramic/inquiry/re-review",
            {"inquiry_id": "INQ-HTTP-1", "knowledge_at": "2027-01-06"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["superseded_record"])
        self.assertIn("WZ-SHOWER-2026-A2", body["late_arriving_record_ids"])
        self.assertEqual(body["receipt"]["applied_record_id"], "WZ-SHOWER-2026-A2")

    def test_re_review_unknown_inquiry_returns_404(self) -> None:
        status, body = self._post(
            "/api/v1/ceramic/inquiry/re-review",
            {"inquiry_id": "INQ-UNKNOWN", "knowledge_at": "2026-12-21"},
        )
        self.assertEqual(status, 404)
        self.assertIn("UNKNOWN_INQUIRY_ID", body["detail"])


if __name__ == "__main__":
    unittest.main()
