"""巡护装备领用许可服务：对 equipment_access 账本的领域封装。

不作为 store 的常规表注册（避免把一次性许可混进 18 个档案模块），但仍保留独
立服务文件承载业务差异，供路由和跨模块调用。
"""
from __future__ import annotations

from typing import Any

from app.equipment_access import ledger


class PatrolEquipmentPermitService:
    MODULE = "patrol_equipment"
    ENTITY = "巡护装备领用许可"
    OPERATION_TERM = "提交许可"
    LIST_FIELDS = ["permit_no", "device_code", "team", "leader", "start", "end"]
    REQUIRED_FIELDS = ["device_code", "start", "end"]
    STATUS_ORDER = ["草稿", "候选", "已确认", "已审核", "已保障", "已领用", "已归还"]
    ACTION_RULES = {
        "提交许可": "已确认",
        "审核通过": "已审核",
        "继续领用": "已领用",
        "归还核销": "已归还",
    }

    # -- 查询 -------------------------------------------------------------
    def available_days(self, device_code: str, start_date: Any, end_date: Any, **kwargs: Any) -> dict[str, Any]:
        return ledger.available_days(device_code, start_date, end_date, **kwargs)

    def available_devices(self, start: Any, end: Any, **kwargs: Any) -> dict[str, Any]:
        return ledger.available_devices(start, end, **kwargs)

    def check(self, device_code: str, start: Any, end: Any, **kwargs: Any) -> dict[str, Any]:
        return ledger.check_availability(device_code, start, end, **kwargs)

    # -- 部署/计划 ---------------------------------------------------------
    def register_deployment(self, device_code: str, start: Any, end: Any, **kwargs: Any) -> dict[str, Any]:
        return ledger.register_deployment(device_code, start, end, **kwargs)

    def record_actual_return(self, **kwargs: Any) -> dict[str, Any]:
        return ledger.record_actual_return(**kwargs)

    # -- 许可 -------------------------------------------------------------
    def create_permit(self, device_code: str, start: Any, end: Any, **kwargs: Any) -> dict[str, Any]:
        return ledger.create_permit(device_code, start, end, **kwargs)

    def submit(self, permit_id: int, **kwargs: Any) -> dict[str, Any]:
        return ledger.submit_permit(permit_id, **kwargs)

    def approve(self, permit_id: int, **kwargs: Any) -> dict[str, Any]:
        return ledger.approve_permit(permit_id, **kwargs)

    def get_permit(self, permit_id: int) -> dict[str, Any] | None:
        return ledger.get_permit(permit_id)

    def list_permits(self, device_code: str | None = None) -> list[dict[str, Any]]:
        return ledger.list_permits(device_code)

    # -- 领用/归还 ---------------------------------------------------------
    def checkout(self, permit_id: int, **kwargs: Any) -> dict[str, Any]:
        return ledger.checkout(permit_id, **kwargs)

    def return_checkout(self, **kwargs: Any) -> dict[str, Any]:
        return ledger.return_checkout(**kwargs)

    def list_checkouts(self, device_code: str | None = None) -> list[dict[str, Any]]:
        return ledger.list_checkouts(device_code)

    # -- 预约/回执 ---------------------------------------------------------
    def reserve(self, device_code: str, start: Any, end: Any, **kwargs: Any) -> dict[str, Any]:
        return ledger.create_reservation(device_code, start, end, **kwargs)

    def get_receipt(self, receipt_id: str) -> dict[str, Any] | None:
        return ledger.get_receipt(receipt_id)

    def continue_from_receipt(self, receipt_id: str, **kwargs: Any) -> dict[str, Any]:
        return ledger.continue_from_receipt(receipt_id, **kwargs)

    def accept_replacement(self, receipt_id: str, replacement_device_code: str, **kwargs: Any) -> dict[str, Any]:
        return ledger.accept_replacement(receipt_id, replacement_device_code, **kwargs)

    # -- 与通用资源路由兼容的列表/详情（/api/patrol_equipment）-------------
    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        rows = ledger.list_permits()
        for field, expected in (filters or {}).items():
            rows = [row for row in rows if expected.casefold() in str(row.get(field, "")).casefold()]
        if keyword:
            rows = [
                row for row in rows
                if keyword.casefold() in str(row.get("permit_no", "")).casefold()
                or keyword.casefold() in str(row.get("device_code", "")).casefold()
            ]
        if status:
            rows = [row for row in rows if row.get("status") == status]
        total = len(rows)
        start = (page - 1) * size
        return rows[start:start + size], total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return ledger.get_permit(entry_id)

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in ("device_code", "start", "end")
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        result = ledger.create_permit(
            str(values["device_code"]), values["start"], values["end"],
            team=str(values.get("team") or ""),
            leader=str(values.get("leader") or ""),
            purpose=str(values.get("purpose") or "巡护装备领用"),
            idempotency_key=str(values.get("idempotency_key") or ""),
        )
        if not result.get("ok"):
            return None, [str(result.get("message", "许可创建失败"))]
        return result["permit"], []

    def domain_snapshot(self) -> dict[str, Any]:
        permits = ledger.list_permits()
        return {
            "module": self.MODULE,
            "entity": self.ENTITY,
            "count": len(permits),
            "by_status": {
                status: sum(1 for row in permits if row.get("status") == status)
                for status in self.STATUS_ORDER
            },
            "deployments": len(ledger.list_deployments()),
            "checkouts": len(ledger.list_checkouts()),
            "reservations": len(ledger.list_reservations()),
        }


patrol_equipment_service = PatrolEquipmentPermitService()
