"""巡护装备领用许可测试。

覆盖需求里的每一条约束：
  - 查询一台设备在哪几天可领
  - 领队只能申领自己负责的队伍时段，不能挤占救护组已确认的出勤
  - 装备管理领用接口消费许可，签出实际占用日期，库管按同一许可核销归还
  - 擦边重叠的早班/晚班、提前交回、班前预约、保障与候选结果
  - 按回执继续领用或接办更换
  - 同一许可重复提交幂等；同一设备重叠时段不得发两份有效领用
  - 待维修设备即使日期空闲也不能领出
  - 审核过的历史领用仍按当时承诺的日期核销
  - 定位器 08:00-12:00 部署 + 11:30 领用 + 11:00/12:00 实际归还的场景

运行：cd backend && .venv/bin/python -m unittest tests.test_equipment_access -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.equipment_access import ledger
from app.services import service_for
from app.store import store


DEVICE = "TRAC-0001"
DEVICE_2 = "TRAC-0002"


def _reset() -> None:
    ledger.reset()
    # 还原被测试改动的装备状态，避免测试之间互相影响。
    for row in store.rows("tracking_device"):
        row["status"] = {"1": "待部署", "2": "已部署", "3": "信号正常"}.get(str(row.get("id")))
        row["pending"] = row.get("id") != 3
        row["abnormal"] = row.get("id") == 2
        row.pop("设备编号", None) if False else None
    for row in store.rows("equipment_mgmt"):
        row["status"] = {1: "在库", 2: "已领用", 3: "使用中"}.get(row.get("id"), row.get("status"))
        row.pop("设备编号", None)
        row.pop("领用许可", None)


class EquipmentAccessTestBase(unittest.TestCase):
    def setUp(self) -> None:
        _reset()
        ledger.set_leader_teams("李队", ["晚班"])
        ledger.set_leader_teams("张队", ["早班"])

    def deploy_morning(self, device: str = DEVICE) -> int:
        result = ledger.register_deployment(
            device, "2026-09-01T08:00", "2026-09-01T12:00", team="早班", leader="张队")
        self.assertTrue(result["ok"], result)
        return result["deployment"]["id"]

    def permit(self, *, start="2026-09-01T11:30", end="2026-09-01T14:00",
               team="晚班", leader="李队", device: str = DEVICE) -> dict:
        result = ledger.create_permit(device, start, end, team=team, leader=leader)
        self.assertTrue(result["ok"], result)
        return result["permit"]


class TestAvailableDays(EquipmentAccessTestBase):
    """按日期查一台设备在哪几天可领。"""

    def test_available_days_lists_free_dates(self):
        self.deploy_morning()
        result = ledger.available_days(DEVICE, "2026-09-01", "2026-09-03", team="晚班", leader="李队")
        self.assertTrue(result["ok"])
        self.assertEqual(result["available_dates"], ["2026-09-02", "2026-09-03"])
        blocked = [day for day in result["days"] if not day["available"]]
        self.assertEqual([day["date"] for day in blocked], ["2026-09-01"])

    def test_available_devices_for_window(self):
        self.deploy_morning()
        result = ledger.available_devices(
            "2026-09-01T08:00", "2026-09-01T12:00", team="晚班", leader="李队")
        self.assertTrue(result["ok"])
        self.assertNotIn(DEVICE, result["available_devices"])

    def test_missing_device_returns_error(self):
        result = ledger.available_days("NOPE-404", "2026-09-01", "2026-09-02")
        self.assertFalse(result["ok"])


class TestTeamAuthorization(EquipmentAccessTestBase):
    """领队只可以申领自己负责的队伍时段。"""

    def test_leader_cannot_claim_other_team(self):
        result = ledger.create_permit(
            DEVICE, "2026-09-02T08:00", "2026-09-02T12:00", team="早班", leader="李队")
        self.assertFalse(result["ok"])
        self.assertEqual(result.get("code"), "TEAM_FORBIDDEN")

    def test_leader_can_claim_own_team(self):
        result = ledger.create_permit(
            DEVICE, "2026-09-02T08:00", "2026-09-02T12:00", team="晚班", leader="李队")
        self.assertTrue(result["ok"])

    def test_non_rescue_leader_cannot_take_rescue_slot(self):
        ledger.register_deployment(
            DEVICE, "2026-09-03T08:00", "2026-09-03T12:00", team="救护组", leader="王队", rescue=True)
        result = ledger.create_permit(
            DEVICE, "2026-09-03T09:00", "2026-09-03T11:00", team="救护组", leader="李队")
        self.assertFalse(result["ok"])
        self.assertEqual(result.get("code"), "TEAM_FORBIDDEN")

    def test_other_team_cannot_squeeze_rescue_attendance(self):
        self.deploy_morning()
        # 先有一份普通许可，随后救护组确认同一时段出勤：许可不能再确认/领用。
        permit = self.permit(start="2026-09-01T09:00", end="2026-09-01T10:00")
        ledger.register_deployment(
            DEVICE, "2026-09-01T08:00", "2026-09-01T12:00", team="救护组", leader="王队", rescue=True)

        query = ledger.check_availability(
            DEVICE, "2026-09-01T09:00", "2026-09-01T10:00", team="晚班", leader="李队")
        self.assertTrue(query["blocked"])
        self.assertTrue(any(c["kind"] == "救护出勤" for c in query["conflicts"]))

        result = ledger.submit_permit(permit["id"])
        self.assertEqual(result.get("code"), "RESCUE_CONFLICT")
        self.assertNotEqual(ledger.get_permit(permit["id"])["status"], "已确认")
        checkout = ledger.checkout(permit["id"])
        self.assertFalse(checkout["ok"])
        self.assertEqual(checkout.get("code"), "RESCUE_CONFLICT")

    def test_new_permit_cannot_be_created_over_rescue_slot(self):
        ledger.register_deployment(
            DEVICE, "2026-09-03T08:00", "2026-09-03T12:00", team="救护组", leader="王队", rescue=True)
        result = ledger.create_permit(
            DEVICE, "2026-09-03T09:00", "2026-09-03T10:00", team="晚班", leader="李队")
        self.assertFalse(result["ok"])
        self.assertEqual(result.get("code"), "RESCUE_CONFLICT")

    def test_rescue_leader_can_use_rescue_slot(self):
        ledger.set_leader_teams("王队", ["救护组"])
        ledger.register_deployment(
            DEVICE, "2026-09-03T08:00", "2026-09-03T12:00", team="救护组", leader="王队", rescue=True)
        result = ledger.create_permit(
            DEVICE, "2026-09-03T09:00", "2026-09-03T11:00", team="救护组", leader="王队")
        self.assertTrue(result["ok"], result)


class TestCheckoutAndReturn(EquipmentAccessTestBase):
    """装备管理领用接口消费许可，签出实际占用日期，库管按同一许可核销。"""

    def test_checkout_signs_actual_dates_and_return_writes_off_same_permit(self):
        permit = self.permit(start="2026-09-02T08:00", end="2026-09-02T12:00")
        ledger.submit_permit(permit["id"])
        checkout = ledger.checkout(permit["id"], operator="库管")
        self.assertTrue(checkout["ok"], checkout)
        signed = checkout["checkout"]
        self.assertEqual(signed["start"], "2026-09-02T08:00")
        self.assertEqual(signed["end"], "2026-09-02T12:00")
        self.assertEqual(signed["status"], "有效")
        self.assertEqual(ledger.get_permit(permit["id"])["status"], "已领用")

        returned = ledger.record_return(permit_id=permit["id"], returned_at="2026-09-02T11:40")
        self.assertTrue(returned["ok"], returned)
        self.assertEqual(returned["record"]["status"], "已核销")
        self.assertEqual(ledger.get_permit(permit["id"])["status"], "已归还")
        self.assertEqual(ledger.get_permit(permit["id"])["actual_end"], "2026-09-02T11:40")

    def test_equipment_action_requires_permit(self):
        service = service_for("equipment_mgmt")
        entry, message = service.run_action(1, "确认领用", {})
        self.assertIsNone(entry)
        self.assertIn("许可", message)

    def test_equipment_action_consumes_permit(self):
        service = service_for("equipment_mgmt")
        permit = ledger.create_permit(
            "装备管理样例1", "2026-09-04T08:00", "2026-09-04T12:00",
            team="晚班", leader="李队")["permit"]
        ledger.submit_permit(permit["id"])
        entry, message = service.run_action(1, "确认领用", {"permit_id": permit["id"]})
        self.assertIsNotNone(entry, message)
        self.assertEqual(entry["status"], "已领用")
        self.assertEqual(ledger.get_permit(permit["id"])["status"], "已领用")

        entry, message = service.run_action(
            1, "归还登记", {"permit_id": permit["id"], "returned_at": "2026-09-04T12:00"})
        self.assertIsNotNone(entry, message)
        self.assertEqual(entry["status"], "在库")
        self.assertEqual(ledger.get_permit(permit["id"])["status"], "已归还")

    def test_permit_device_must_match_equipment(self):
        service = service_for("equipment_mgmt")
        permit = self.permit()
        entry, message = service.run_action(1, "确认领用", {"permit_id": permit["id"]})
        self.assertIsNone(entry)
        self.assertIn("不一致", message)


class TestOverlapAndEarlyReturn(EquipmentAccessTestBase):
    """擦边重叠、提前交回、班前预约与回执续用。"""

    def test_touching_windows_do_not_overlap(self):
        self.deploy_morning()
        query = ledger.check_availability(
            DEVICE, "2026-09-01T12:00", "2026-09-01T14:00", team="晚班", leader="李队")
        self.assertTrue(query["available"], query)
        self.assertFalse(query["conflicts"])

    def test_1130_query_is_candidate_when_morning_still_planned(self):
        self.deploy_morning()
        query = ledger.check_availability(
            DEVICE, "2026-09-01T11:30", "2026-09-01T14:00", team="晚班", leader="李队")
        self.assertFalse(query["available"])
        self.assertTrue(query["candidate"])
        self.assertFalse(query["blocked"])
        self.assertEqual(query["conflicts"][0]["kind"], "部署计划")

    def test_early_return_1100_allows_late_shift_checkout(self):
        deployment_id = self.deploy_morning()
        query = ledger.check_availability(
            DEVICE, "2026-09-01T11:30", "2026-09-01T14:00", team="晚班", leader="李队")
        receipt_id = query["receipt"]["receipt_id"]
        permit = self.permit()
        submitted = ledger.submit_permit(permit["id"])
        self.assertEqual(submitted["permit"]["status"], "候选")

        blocked = ledger.checkout(permit["id"])
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked.get("code"), "TIME_CONFLICT")
        self.assertEqual(blocked["receipt"]["status"], "候选")

        returned = ledger.record_actual_return(
            deployment_id=deployment_id, returned_at="2026-09-01T11:00")
        self.assertTrue(returned["ok"], returned)

        followed = ledger.continue_from_receipt(receipt_id, actual_start="2026-09-01T11:30")
        self.assertTrue(followed["ok"], followed)
        self.assertEqual(followed["checkout"]["permit_id"], permit["id"])
        self.assertEqual(followed["checkout"]["start"], "2026-09-01T11:30")

        final = ledger.record_return(permit_id=permit["id"], returned_at="2026-09-01T14:00")
        self.assertTrue(final["ok"], final)
        self.assertEqual(final["record"]["status"], "已核销")

    def test_return_at_1200_keeps_1130_blocked(self):
        deployment_id = self.deploy_morning()
        ledger.record_actual_return(deployment_id=deployment_id, returned_at="2026-09-01T12:00")

        query = ledger.check_availability(
            DEVICE, "2026-09-01T11:30", "2026-09-01T14:00", team="晚班", leader="李队")
        self.assertFalse(query["available"])
        self.assertTrue(query["blocked"])
        self.assertFalse(query["candidate"])

        permit = self.permit()
        submitted = ledger.submit_permit(permit["id"])
        self.assertEqual(submitted["permit"]["status"], "候选")
        blocked = ledger.checkout(permit["id"])
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked.get("code"), "TIME_CONFLICT")
        self.assertTrue(blocked["receipt"]["next_actions"])

        # 12:00 之后开始则不受早班影响。
        later = ledger.check_availability(
            DEVICE, "2026-09-01T12:00", "2026-09-01T14:00", team="晚班", leader="李队")
        self.assertTrue(later["available"], later)

    def test_receipt_offers_replacement_when_blocked(self):
        self.deploy_morning()
        permit = self.permit()
        ledger.submit_permit(permit["id"])
        blocked = ledger.checkout(permit["id"])
        self.assertFalse(blocked["ok"])
        receipt_id = blocked["receipt"]["receipt_id"]
        self.assertIn("接办更换", blocked["receipt"]["next_actions"])

        replacement = ledger.accept_replacement(receipt_id, DEVICE_2)
        self.assertTrue(replacement["ok"], replacement)
        self.assertEqual(replacement["checkout"]["device_code"], DEVICE_2)
        self.assertEqual(replacement["replacement"], {"from": DEVICE, "to": DEVICE_2})

    def test_reservation_guarantee_vs_candidate(self):
        guarantee = ledger.create_reservation(
            DEVICE, "2026-09-05T08:00", "2026-09-05T12:00",
            team="晚班", leader="李队", mode="guarantee")
        self.assertTrue(guarantee["ok"], guarantee)
        self.assertTrue(guarantee["guarantee"]["committed"])
        self.assertEqual(guarantee["guarantee"]["responsible"], "李队")
        self.assertIsNone(guarantee["candidate"])

        candidate = ledger.create_reservation(
            DEVICE, "2026-09-06T08:00", "2026-09-06T12:00",
            team="晚班", leader="李队", mode="candidate")
        self.assertTrue(candidate["ok"], candidate)
        self.assertFalse(candidate["candidate"]["committed"])
        self.assertIsNone(candidate["guarantee"])
        self.assertIn("继续领用", candidate["receipt"]["next_actions"])

    def test_guarantee_blocks_competing_reservation(self):
        ledger.create_reservation(
            DEVICE, "2026-09-05T08:00", "2026-09-05T12:00",
            team="晚班", leader="李队", mode="guarantee")
        query = ledger.check_availability(
            DEVICE, "2026-09-05T08:00", "2026-09-05T12:00", team="晚班", leader="李队")
        self.assertTrue(any(c["kind"] == "保障预约" for c in query["conflicts"]), query)

    def test_guarantee_accepts_soft_plan_conflict_but_candidate_is_clear(self):
        # 只有计划占用时仍可登记保障（承诺由领队兑现），但实际领用还要看归还。
        self.deploy_morning()
        guarantee = ledger.create_reservation(
            DEVICE, "2026-09-01T11:30", "2026-09-01T14:00",
            team="晚班", leader="李队", mode="guarantee")
        self.assertTrue(guarantee["ok"], guarantee)
        self.assertFalse(guarantee["downgraded"])
        self.assertTrue(guarantee["guarantee"]["committed"])
        checkout = ledger.checkout(self.permit()["id"])
        self.assertFalse(checkout["ok"])

    def test_guarantee_downgrades_when_hard_conflict_exists(self):
        # 历史已实际占用（硬冲突）时，保障只能退化为候选。
        deployment_id = self.deploy_morning()
        ledger.record_actual_return(deployment_id=deployment_id, returned_at="2026-09-01T12:00")
        result = ledger.create_reservation(
            DEVICE, "2026-09-01T11:30", "2026-09-01T14:00",
            team="晚班", leader="李队", mode="guarantee")
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["downgraded"])
        self.assertIsNone(result["guarantee"])
        self.assertFalse(result["candidate"]["committed"])
        self.assertTrue(result["conflicts"])

    def test_candidate_does_not_commit(self):
        ledger.create_reservation(
            DEVICE, "2026-09-06T08:00", "2026-09-06T12:00",
            team="晚班", leader="李队", mode="candidate")
        query = ledger.check_availability(
            DEVICE, "2026-09-06T08:00", "2026-09-06T12:00", team="晚班", leader="李队")
        self.assertFalse(any(c["kind"] == "保障预约" for c in query["conflicts"]), query)


class TestIdempotencyAndExclusivity(EquipmentAccessTestBase):
    """同一许可重复提交只生效一次；同一设备重叠时段不得发两份有效领用。"""

    def test_duplicate_permit_submission_is_idempotent(self):
        result = ledger.create_permit(
            DEVICE, "2026-09-02T08:00", "2026-09-02T12:00",
            team="晚班", leader="李队", idempotency_key="submit-1")
        first = ledger.submit_permit(result["permit"]["id"], idempotency_key="submit-1")
        second = ledger.submit_permit(result["permit"]["id"], idempotency_key="submit-1")
        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        self.assertTrue(second.get("duplicate"))
        self.assertEqual(len(ledger.list_permits(DEVICE)), 1)

    def test_duplicate_create_with_same_key_returns_same_permit(self):
        first = ledger.create_permit(
            DEVICE, "2026-09-02T08:00", "2026-09-02T12:00",
            team="晚班", leader="李队", idempotency_key="key-1")
        second = ledger.create_permit(
            DEVICE, "2026-09-02T08:00", "2026-09-02T12:00",
            team="晚班", leader="李队", idempotency_key="key-1")
        self.assertTrue(second.get("duplicate"))
        self.assertEqual(first["permit"]["id"], second["permit"]["id"])

    def test_duplicate_checkout_only_signs_once(self):
        permit = self.permit()
        ledger.submit_permit(permit["id"])
        first = ledger.checkout(permit["id"], idempotency_key="co-1")
        second = ledger.checkout(permit["id"], idempotency_key="co-1")
        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        self.assertTrue(second.get("duplicate"))
        self.assertEqual(first["checkout"]["id"], second["checkout"]["id"])
        self.assertEqual(len(ledger.list_checkouts(DEVICE)), 1)

    def test_checkout_after_return_is_not_reopened(self):
        permit = self.permit()
        ledger.submit_permit(permit["id"])
        self.assertTrue(ledger.checkout(permit["id"])["ok"])
        ledger.record_return(permit_id=permit["id"], returned_at="2026-09-01T13:00")

        again = ledger.checkout(permit["id"])
        self.assertFalse(again["ok"])
        self.assertTrue(again.get("duplicate"))
        self.assertEqual(again.get("code"), "ALREADY_CHECKED_OUT")
        self.assertEqual(len(ledger.list_checkouts(DEVICE)), 1)

    def test_duplicate_return_only_writes_off_once(self):
        permit = self.permit()
        ledger.submit_permit(permit["id"])
        ledger.checkout(permit["id"])
        first = ledger.record_return(permit_id=permit["id"], returned_at="2026-09-01T13:00")
        second = ledger.record_return(permit_id=permit["id"], returned_at="2026-09-01T13:30")
        self.assertTrue(first["ok"])
        self.assertTrue(second.get("duplicate"))
        self.assertEqual(second["checkout"]["actual_end"], "2026-09-01T13:00")

    def test_first_checkout_wins_between_two_confirmed_permits(self):
        early = ledger.create_permit(
            DEVICE, "2026-09-08T08:00", "2026-09-08T12:00", team="晚班", leader="李队")["permit"]
        late = ledger.create_permit(
            DEVICE, "2026-09-08T08:00", "2026-09-08T12:00", team="早班", leader="张队")["permit"]
        ledger.submit_permit(early["id"])
        ledger.submit_permit(late["id"])
        self.assertTrue(ledger.checkout(early["id"])["ok"])
        blocked = ledger.checkout(late["id"])
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked.get("code"), "CHECKOUT_CONFLICT")
        self.assertEqual(len(ledger.list_checkouts(DEVICE)), 1)

    def test_overlapping_checkouts_blocked(self):
        first = self.permit()
        ledger.submit_permit(first["id"])
        self.assertTrue(ledger.checkout(first["id"])["ok"])

        second = self.permit(start="2026-09-01T12:30", end="2026-09-01T15:00")
        ledger.submit_permit(second["id"])
        blocked = ledger.checkout(second["id"])
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked.get("code"), "CHECKOUT_CONFLICT")
        self.assertEqual(len(ledger.list_checkouts(DEVICE)), 1)

    def test_non_overlapping_checkout_allowed_after_return(self):
        first = self.permit()
        ledger.submit_permit(first["id"])
        ledger.checkout(first["id"])
        ledger.record_return(permit_id=first["id"], returned_at="2026-09-01T12:30")

        second = self.permit(start="2026-09-01T12:30", end="2026-09-01T15:00")
        ledger.submit_permit(second["id"])
        allowed = ledger.checkout(second["id"])
        self.assertTrue(allowed["ok"], allowed)


class TestRepairAndHistoricalPermits(EquipmentAccessTestBase):
    """待维修不能领出；审核过的历史领用仍按承诺日期核销。"""

    def test_under_repair_device_cannot_be_checked_out_even_if_free(self):
        service = service_for("equipment_mgmt")
        entry, _ = service.run_action(3, "报修处理", {})
        self.assertEqual(entry["status"], "待维修")

        query = ledger.check_availability(
            "装备管理样例3", "2026-09-10T08:00", "2026-09-10T12:00", team="晚班", leader="李队")
        self.assertTrue(query["blocked"])
        self.assertEqual(query.get("code"), "EQUIPMENT_UNDER_REPAIR")
        self.assertFalse(query["available"])

        permit = ledger.create_permit(
            "装备管理样例3", "2026-09-10T08:00", "2026-09-10T12:00", team="晚班", leader="李队")
        self.assertTrue(permit["ok"])
        checkout = ledger.checkout(permit["permit"]["id"])
        self.assertFalse(checkout["ok"])
        self.assertEqual(checkout.get("code"), "EQUIPMENT_UNDER_REPAIR")
        self.assertIn("待维修", checkout["message"])

    def test_under_repair_device_day_query_marks_all_days_unavailable(self):
        service = service_for("equipment_mgmt")
        service.run_action(3, "报修处理", {})
        days = ledger.available_days("装备管理样例3", "2026-09-10", "2026-09-11", team="晚班", leader="李队")
        self.assertEqual(days["available_dates"], [])
        self.assertTrue(all(not day["available"] for day in days["days"]))

    def test_approved_permit_writes_off_promised_dates(self):
        permit = self.permit(start="2026-09-07T08:00", end="2026-09-07T18:00")
        approved = ledger.approve_permit(
            permit["id"], operator="管理员",
            promised_start="2026-09-07T08:00", promised_end="2026-09-07T12:00")
        self.assertTrue(approved["ok"], approved)
        self.assertEqual(approved["permit"]["status"], "已审核")
        self.assertEqual(approved["permit"]["promised_end"], "2026-09-07T12:00")

        checkout = ledger.checkout(permit["id"])
        self.assertTrue(checkout["ok"], checkout)
        self.assertEqual(checkout["checkout"]["promised_end"], "2026-09-07T12:00")

        returned = ledger.record_return(permit_id=permit["id"], returned_at="2026-09-07T15:00")
        self.assertTrue(returned["ok"], returned)
        record = returned["record"]
        # 核销按审核时承诺的日期锁定，实际归还时间只用于释放设备。
        self.assertEqual(record["writeoff_end"], "2026-09-07T12:00")
        self.assertEqual(record["writeoff_basis"], "approved_promised_dates")
        self.assertEqual(record["actual_end"], "2026-09-07T15:00")
        self.assertEqual(record["planned_end"], "2026-09-07T18:00")

    def test_approved_history_releases_device_at_actual_return(self):
        permit = self.permit(start="2026-09-07T08:00", end="2026-09-07T12:00")
        ledger.approve_permit(permit["id"], promised_end="2026-09-07T12:00")
        ledger.checkout(permit["id"])
        ledger.record_return(permit_id=permit["id"], returned_at="2026-09-07T11:30")

        query = ledger.check_availability(
            DEVICE, "2026-09-07T11:30", "2026-09-07T14:00", team="晚班", leader="李队")
        self.assertTrue(query["available"], query)


class TestLocatorScenario(EquipmentAccessTestBase):
    """需求点名的定位器 08:00-12:00 + 11:30 领用 + 11:00/12:00 归还场景。"""

    def _run(self, returned_at: str) -> dict:
        deployment = ledger.register_deployment(
            DEVICE, "2026-09-01T08:00", "2026-09-01T12:00", team="早班", leader="张队")
        self.assertTrue(deployment["ok"])
        query = ledger.check_availability(
            DEVICE, "2026-09-01T11:30", "2026-09-01T14:00", team="晚班", leader="李队")
        permit = self.permit()
        ledger.submit_permit(permit["id"])
        first_checkout = ledger.checkout(permit["id"])
        ledger.record_actual_return(
            deployment_id=deployment["deployment"]["id"], returned_at=returned_at)
        followed = ledger.continue_from_receipt(
            query["receipt"]["receipt_id"], actual_start="2026-09-01T11:30")
        result = {
            "query": query,
            "permit": permit,
            "first_checkout": first_checkout,
            "followed": followed,
        }
        if followed.get("ok"):
            result["return"] = ledger.record_return(
                permit_id=permit["id"], returned_at="2026-09-01T14:00")
        return result

    def test_return_at_1100_then_follow_receipt_to_checkout(self):
        result = self._run("2026-09-01T11:00")
        self.assertTrue(result["query"]["candidate"])
        self.assertFalse(result["first_checkout"]["ok"])
        self.assertTrue(result["followed"]["ok"], result["followed"])
        self.assertEqual(result["followed"]["checkout"]["start"], "2026-09-01T11:30")
        self.assertTrue(result["return"]["ok"])
        self.assertEqual(result["return"]["record"]["status"], "已核销")

    def test_return_at_1200_keeps_window_blocked(self):
        result = self._run("2026-09-01T12:00")
        self.assertTrue(result["query"]["candidate"])
        self.assertFalse(result["first_checkout"]["ok"])
        self.assertFalse(result["followed"]["ok"])
        self.assertEqual(result["followed"].get("code"), "TIME_CONFLICT")
        self.assertTrue(result["followed"]["receipt"]["next_actions"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
