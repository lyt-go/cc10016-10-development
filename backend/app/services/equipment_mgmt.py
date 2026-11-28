"""装备管理领域服务：档案状态流转 + 消费巡护装备领用许可的领用/归还接口。"""
from __future__ import annotations

from typing import Any

from app.equipment_access import ledger
from app.services.base import BaseModuleService


class EquipmentMgmtService(BaseModuleService):
    MODULE = "equipment_mgmt"
    ENTITY = "装备档案"
    OPERATION_TERM = "确认领用"
    LIST_FIELDS = ["设备编号", "装备名称", "装备类型", "购入日期", "使用状态", "保管人", "存放位置", "上次维护", "备注说明"]
    REQUIRED_FIELDS = ["装备名称", "装备类型", "购入日期"]
    STATUS_ORDER = ["在库", "已领用", "使用中", "待维修"]
    ACTION_RULES = {"确认领用": "已领用", "归还登记": "使用中", "报修处理": "待维修"}
    NEGATIVE_ACTIONS = []

    # -- 领用接口消费巡护装备领用许可 -------------------------------------
    def run_action(
        self,
        entry_id: int,
        action: str,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        values = values or {}
        if action == "确认领用":
            return self._checkout_with_permit(entry_id, values)
        if action == "归还登记":
            return self._return_with_permit(entry_id, values)
        if action == "报修处理":
            return self._report_repair(entry_id, values)
        return super().run_action(entry_id, action)

    def _device_code(self, entry: dict[str, Any]) -> str:
        code = str(entry.get("设备编号") or entry.get("装备名称") or entry.get("id") or "").strip()
        if code and not str(entry.get("设备编号") or "").strip():
            # 老档案没有设备编号时，用档案 id 生成稳定编号并回填。
            entry["设备编号"] = code
        return code

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super().create_entry(values)
        if entry is not None and not entry.get("设备编号"):
            entry["设备编号"] = f"EQ-{int(entry['id']):04d}"
        return entry, missing

    def _checkout_with_permit(
        self, entry_id: int, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        entry = store_find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        permit_id = values.get("permit_id") or values.get("领用许可")
        if permit_id in (None, ""):
            return None, "确认领用必须消费一笔巡护装备领用许可（permit_id）"
        try:
            permit_id = int(permit_id)
        except (TypeError, ValueError):
            return None, "领用许可编号不合法"

        permit = ledger.get_permit(permit_id)
        if permit is None:
            return None, f"领用许可 {permit_id} 不存在"
        device_code = self._device_code(entry)
        if str(permit.get("device_code")) != device_code:
            return None, (
                f"领用许可 {permit_id} 对应设备 {permit.get('device_code')}，"
                f"与当前装备 {device_code} 不一致"
            )

        result = ledger.checkout(
            permit_id,
            actual_start=values.get("actual_start") or values.get("实际开始"),
            actual_end=values.get("actual_end") or values.get("实际归还"),
            operator=str(values.get("operator") or values.get("经办人") or ""),
            receipt_id=values.get("receipt_id") or values.get("回执编号"),
        )
        if not result.get("ok"):
            return None, str(result.get("message", "领用失败"))
        entry["status"] = "已领用"
        entry["pending"] = True
        entry["abnormal"] = False
        entry["领用许可"] = permit.get("permit_no") or permit_id
        return entry, "装备已确认领用，实际占用日期已签出"

    def _return_with_permit(
        self, entry_id: int, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        entry = store_find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        permit_id = values.get("permit_id") or values.get("领用许可")
        checkout_id = values.get("checkout_id") or values.get("领用记录")
        if permit_id is None and checkout_id is None:
            # 没有显式许可时，按该设备尚未核销的领用找到同一笔许可。
            device_code = self._device_code(entry)
            active = [
                row for row in ledger.list_checkouts(device_code)
                if str(row.get("status")) not in {"已核销", "已归还"}
            ]
            if len(active) == 1:
                permit_id = active[0]["permit_id"]
            elif not active:
                return None, f"装备 {device_code} 没有尚未核销的领用许可"
            else:
                return None, f"装备 {device_code} 存在多笔未核销领用，请指定 permit_id"
        result = ledger.record_return(
            permit_id=int(permit_id) if permit_id not in (None, "") else None,
            checkout_id=int(checkout_id) if checkout_id not in (None, "") else None,
            returned_at=values.get("returned_at") or values.get("实际归还"),
            operator=str(values.get("operator") or values.get("经办人") or ""),
        )
        if not result.get("ok"):
            return None, str(result.get("message", "归还失败"))
        entry["status"] = "在库"
        entry["pending"] = False
        entry["abnormal"] = False
        return entry, "归还已按同一笔领用许可核销"

    def _report_repair(
        self, entry_id: int, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        entry = store_find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        device_code = self._device_code(entry)
        active = [
            row for row in ledger.list_checkouts(device_code)
            if str(row.get("status")) not in {"已核销", "已归还"}
        ]
        if active:
            return None, "设备尚有未核销的领用，先归还再报修"
        entry["status"] = "待维修"
        entry["pending"] = True
        entry["abnormal"] = True
        return entry, "装备已转为待维修，不能从装备库领出"

    # -- 供其他模块/接口读取的能力 ---------------------------------------
    def available_days(self, device_code: str, start_date: Any, end_date: Any, **kwargs: Any) -> dict[str, Any]:
        return ledger.available_days(device_code, start_date, end_date, **kwargs)

    def available_devices(self, start: Any, end: Any, **kwargs: Any) -> dict[str, Any]:
        return ledger.available_devices(start, end, **kwargs)

    def check_availability(self, device_code: str, start: Any, end: Any, **kwargs: Any) -> dict[str, Any]:
        return ledger.check_availability(device_code, start, end, **kwargs)

    def create_permit(self, device_code: str, start: Any, end: Any, **kwargs: Any) -> dict[str, Any]:
        return ledger.create_permit(device_code, start, end, **kwargs)

    def reserve(self, device_code: str, start: Any, end: Any, **kwargs: Any) -> dict[str, Any]:
        return ledger.create_reservation(device_code, start, end, **kwargs)


def store_find(module: str, entry_id: int) -> dict[str, Any] | None:
    from app.store import store
    return store.find(module, entry_id)
