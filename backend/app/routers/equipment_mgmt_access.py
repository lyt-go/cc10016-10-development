"""装备管理路径下的领用/归还兼容接口。

需求描述的是“装备管理的领用接口消费巡护装备领用许可”，这里把同一批领域操作
挂在 /api/equipment_mgmt 下，便于按装备管理模块调用；实现仍复用
``app.equipment_access.ledger``，与 /api/patrol-equipment 完全等价。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from app.equipment_access import ledger

router = APIRouter(prefix="/api/equipment_mgmt", tags=["装备管理领用"])


class CheckoutBody(BaseModel):
    permit_id: int
    actual_start: str | None = None
    actual_end: str | None = None
    operator: str = ""
    receipt_id: str | None = None
    idempotency_key: str = ""


class ReturnBody(BaseModel):
    permit_id: int | None = None
    checkout_id: int | None = None
    deployment_id: int | None = None
    device_code: str | None = None
    returned_at: str | None = None
    operator: str = ""
    receipt_id: str | None = None


@router.get("/available-days")
def available_days(
    device_code: str = Query(...),
    start_date: str = Query(...),
    end_date: str = Query(...),
    team: str = Query(default=""),
    leader: str = Query(default=""),
) -> dict[str, Any]:
    result = ledger.available_days(device_code, start_date, end_date, team=team, leader=leader)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message", "设备不存在"))
    return result


@router.get("/availability")
def availability(
    device_code: str = Query(...),
    start: str = Query(...),
    end: str = Query(...),
    team: str = Query(default=""),
    leader: str = Query(default=""),
) -> dict[str, Any]:
    result = ledger.check_availability(device_code, start, end, team=team, leader=leader)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message", "设备不存在"))
    return result


@router.post("/checkout")
def checkout(body: CheckoutBody) -> dict[str, Any]:
    result = ledger.checkout(
        body.permit_id, actual_start=body.actual_start, actual_end=body.actual_end,
        operator=body.operator, receipt_id=body.receipt_id,
        idempotency_key=body.idempotency_key,
    )
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail={
            "message": result.get("message", "领用失败"),
            "code": result.get("code"),
            "conflicts": result.get("conflicts", []),
            "receipt": result.get("receipt"),
            "duplicate": result.get("duplicate", False),
        })
    return result


@router.post("/return")
def return_equipment(body: ReturnBody) -> dict[str, Any]:
    result = ledger.record_return(
        permit_id=body.permit_id, checkout_id=body.checkout_id,
        deployment_id=body.deployment_id, device_code=body.device_code,
        returned_at=body.returned_at, operator=body.operator, receipt_id=body.receipt_id,
    )
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("message", "归还登记失败"))
    return result


@router.get("/checkouts")
def checkouts(device_code: str | None = Query(default=None)) -> dict[str, Any]:
    return {"items": ledger.list_checkouts(device_code)}
