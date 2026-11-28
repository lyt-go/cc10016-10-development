"""巡护装备领用许可 API：可领日期查询、许可、预约回执、领用签出与归还核销。

路由只负责参数整理和把领域结果转成 HTTP；所有时间冲突判断都在
``app.equipment_access`` 里完成。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.equipment_access import ledger

router = APIRouter(prefix="/api/patrol-equipment", tags=["巡护装备领用许可"])


# ---------------------------------------------------------------------------
# 请求体
# ---------------------------------------------------------------------------


class DeploymentPayload(BaseModel):
    device_code: str
    start: str
    end: str
    team: str = ""
    leader: str = ""
    status: str = "有效"
    purpose: str = "部署"
    note: str = ""
    rescue: bool = False


class PermitPayload(BaseModel):
    device_code: str
    start: str
    end: str
    team: str = ""
    leader: str = ""
    purpose: str = "巡护装备领用"
    note: str = ""
    permit_no: str = ""
    idempotency_key: str = ""
    auto_submit: bool = False


class PermitSubmitPayload(BaseModel):
    operator: str = ""
    idempotency_key: str = ""


class PermitApprovePayload(BaseModel):
    operator: str = ""
    promised_start: str | None = None
    promised_end: str | None = None


class ReservationPayload(BaseModel):
    device_code: str
    start: str
    end: str
    team: str = ""
    leader: str = ""
    mode: str = "auto"
    responsible: str = ""
    permit_id: int | None = None
    idempotency_key: str = ""
    note: str = ""


class CheckoutPayload(BaseModel):
    actual_start: str | None = None
    actual_end: str | None = None
    operator: str = ""
    receipt_id: str | None = None
    idempotency_key: str = ""


class ReturnPayload(BaseModel):
    permit_id: int | None = None
    checkout_id: int | None = None
    deployment_id: int | None = None
    device_code: str | None = None
    returned_at: str | None = None
    operator: str = ""
    receipt_id: str | None = None


class FollowPayload(BaseModel):
    actual_start: str | None = None
    actual_end: str | None = None
    operator: str = ""


class ReplacementPayload(BaseModel):
    replacement_device_code: str
    actual_start: str | None = None
    actual_end: str | None = None
    operator: str = ""


class TeamPayload(BaseModel):
    teams: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 巡护记录衔接
# ---------------------------------------------------------------------------


class PatrolPermitPayload(BaseModel):
    device_code: str
    start: str
    end: str
    team: str = ""
    leader: str = ""


@router.post("/patrols/{patrol_id}/permit")
def issue_permit_for_patrol(patrol_id: int, payload: PatrolPermitPayload) -> dict[str, Any]:
    """为巡护记录开装备领用许可。"""
    from app.cross_module_equipment import issue_permit_for_patrol as issue

    result = issue(
        patrol_id, payload.device_code, payload.start, payload.end,
        team=payload.team, leader=payload.leader,
    )
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------


@router.get("/devices/{device_code}/available-days")
def available_days(
    device_code: str,
    start_date: str = Query(..., description="查询起始日期"),
    end_date: str = Query(..., description="查询结束日期"),
    team: str = Query(default=""),
    leader: str = Query(default=""),
    daily_start: str = Query(default="08:00"),
    daily_end: str = Query(default="18:00"),
) -> dict[str, Any]:
    """按日期查一台设备哪几天可领。"""
    result = ledger.available_days(
        device_code, start_date, end_date,
        team=team, leader=leader, daily_start=daily_start, daily_end=daily_end,
    )
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message", "设备不存在"))
    return result


@router.get("/devices/{device_code}/blocked-days")
def blocked_days(
    device_code: str,
    start_date: str = Query(...),
    end_date: str = Query(...),
    team: str = Query(default=""),
    leader: str = Query(default=""),
) -> dict[str, Any]:
    """按日期查一台设备哪些天不可领，返回占用原因。"""
    result = ledger.available_days(device_code, start_date, end_date, team=team, leader=leader)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message", "设备不存在"))
    return {
        "ok": True,
        "device_code": result["device_code"],
        "blocked_dates": [day["date"] for day in result["days"] if not day["available"]],
        "days": result["days"],
        "message": "占用日期查询完成",
    }


@router.get("/available-devices")
def available_devices(
    start: str = Query(...),
    end: str = Query(...),
    team: str = Query(default=""),
    leader: str = Query(default=""),
) -> dict[str, Any]:
    """按时间窗查所有可领设备编号。"""
    result = ledger.available_devices(start, end, team=team, leader=leader)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("message", "查询失败"))
    return result


@router.get("/devices/{device_code}/availability")
def check_availability(
    device_code: str,
    start: str = Query(...),
    end: str = Query(...),
    team: str = Query(default=""),
    leader: str = Query(default=""),
) -> dict[str, Any]:
    """查询某设备在某时间窗能否领用，返回占用冲突与回执。"""
    result = ledger.check_availability(device_code, start, end, team=team, leader=leader)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message", "设备不存在"))
    return result


# ---------------------------------------------------------------------------
# 部署 / 计划
# ---------------------------------------------------------------------------


@router.post("/deployments")
def create_deployment(payload: DeploymentPayload) -> dict[str, Any]:
    result = ledger.register_deployment(
        payload.device_code, payload.start, payload.end,
        team=payload.team, leader=payload.leader, status=payload.status,
        purpose=payload.purpose, note=payload.note, rescue=payload.rescue,
    )
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("message", "部署登记失败"))
    return result


@router.get("/deployments")
def list_deployments(device_code: str | None = Query(default=None)) -> dict[str, Any]:
    return {"items": ledger.list_deployments(device_code)}


@router.put("/leaders/{leader}/teams")
def set_leader_teams(leader: str, payload: TeamPayload) -> dict[str, Any]:
    """登记领队负责的队伍，用于限制其只能申领自己的时段。"""
    return ledger.set_leader_teams(leader, payload.teams)


# ---------------------------------------------------------------------------
# 许可
# ---------------------------------------------------------------------------


@router.post("/permits")
def create_permit(payload: PermitPayload) -> dict[str, Any]:
    result = ledger.create_permit(
        payload.device_code, payload.start, payload.end,
        team=payload.team, leader=payload.leader, purpose=payload.purpose,
        note=payload.note, permit_no=payload.permit_no,
        idempotency_key=payload.idempotency_key,
    )
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("message", "许可创建失败"))
    if payload.auto_submit:
        submitted = ledger.submit_permit(result["permit"]["id"], idempotency_key=payload.idempotency_key)
        submitted.setdefault("permit", result["permit"])
        return submitted
    return result


@router.get("/permits")
def list_permits(device_code: str | None = Query(default=None)) -> dict[str, Any]:
    return {"items": ledger.list_permits(device_code)}


@router.get("/permits/{permit_id}")
def get_permit(permit_id: int) -> dict[str, Any]:
    permit = ledger.get_permit(permit_id)
    if permit is None:
        raise HTTPException(status_code=404, detail=f"领用许可 {permit_id} 不存在")
    return permit


@router.post("/permits/{permit_id}/submit")
def submit_permit(permit_id: int, payload: PermitSubmitPayload) -> dict[str, Any]:
    return ledger.submit_permit(
        permit_id, idempotency_key=payload.idempotency_key, operator=payload.operator)


@router.post("/permits/{permit_id}/approve")
def approve_permit(permit_id: int, payload: PermitApprovePayload) -> dict[str, Any]:
    result = ledger.approve_permit(
        permit_id, operator=payload.operator,
        promised_start=payload.promised_start, promised_end=payload.promised_end,
    )
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("message", "审核失败"))
    return result


# ---------------------------------------------------------------------------
# 预约 / 回执
# ---------------------------------------------------------------------------


@router.post("/reservations")
def create_reservation(payload: ReservationPayload) -> dict[str, Any]:
    result = ledger.create_reservation(
        payload.device_code, payload.start, payload.end,
        team=payload.team, leader=payload.leader, mode=payload.mode,
        responsible=payload.responsible, permit_id=payload.permit_id,
        idempotency_key=payload.idempotency_key, note=payload.note,
    )
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("message", "预约登记失败"))
    return result


@router.get("/reservations")
def list_reservations(device_code: str | None = Query(default=None)) -> dict[str, Any]:
    return {"items": ledger.list_reservations(device_code)}


@router.get("/receipts")
def list_receipts() -> dict[str, Any]:
    return {"items": ledger.list_receipts()}


@router.get("/receipts/{receipt_id}")
def get_receipt(receipt_id: str) -> dict[str, Any]:
    receipt = ledger.get_receipt(receipt_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail=f"回执 {receipt_id} 不存在")
    return receipt


@router.post("/receipts/{receipt_id}/continue")
def continue_from_receipt(receipt_id: str, payload: FollowPayload) -> dict[str, Any]:
    """晚班按回执继续领用。"""
    result = ledger.continue_from_receipt(
        receipt_id, actual_start=payload.actual_start,
        actual_end=payload.actual_end, operator=payload.operator)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail={
            "message": result.get("message", "按回执领用失败"),
            "code": result.get("code"),
            "conflicts": result.get("conflicts", []),
            "alternatives": result.get("alternatives", []),
            "receipt": result.get("receipt"),
        })
    return result


@router.post("/receipts/{receipt_id}/replacement")
def accept_replacement(receipt_id: str, payload: ReplacementPayload) -> dict[str, Any]:
    """晚班按回执接办更换设备。"""
    result = ledger.accept_replacement(
        receipt_id, payload.replacement_device_code,
        actual_start=payload.actual_start, actual_end=payload.actual_end,
        operator=payload.operator)
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail={
            "message": result.get("message", "接办更换失败"),
            "code": result.get("code"),
            "conflicts": result.get("conflicts", []),
            "alternatives": result.get("alternatives", []),
        })
    return result


# ---------------------------------------------------------------------------
# 领用 / 归还（装备管理领用接口）
# ---------------------------------------------------------------------------


@router.post("/permits/{permit_id}/checkout")
def checkout(permit_id: int, payload: CheckoutPayload) -> dict[str, Any]:
    """装备管理领用接口：消费巡护装备领用许可并签出实际占用日期。"""
    result = ledger.checkout(
        permit_id, actual_start=payload.actual_start, actual_end=payload.actual_end,
        receipt_id=payload.receipt_id, operator=payload.operator,
        idempotency_key=payload.idempotency_key,
    )
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail={
            "message": result.get("message", "领用失败"),
            "code": result.get("code"),
            "conflicts": result.get("conflicts", []),
            "alternatives": result.get("alternatives", []),
            "receipt": result.get("receipt"),
            "duplicate": result.get("duplicate", False),
        })
    return result


@router.get("/checkouts")
def list_checkouts(device_code: str | None = Query(default=None)) -> dict[str, Any]:
    return {"items": ledger.list_checkouts(device_code)}


@router.post("/returns")
def return_equipment(payload: ReturnPayload) -> dict[str, Any]:
    """库管按同一笔许可核销归还；也可登记部署实际交回时间。"""
    result = ledger.record_return(
        permit_id=payload.permit_id,
        checkout_id=payload.checkout_id,
        deployment_id=payload.deployment_id,
        device_code=payload.device_code,
        returned_at=payload.returned_at,
        operator=payload.operator,
        receipt_id=payload.receipt_id,
    )
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("message", "归还登记失败"))
    return result


# ---------------------------------------------------------------------------
# 兼容别名：装备管理路径下的领用/归还接口，以及查询参数风格的日期查询
# ---------------------------------------------------------------------------


@router.get("/available-days")
def available_days_by_query(
    device_code: str = Query(...),
    start_date: str = Query(...),
    end_date: str = Query(...),
    team: str = Query(default=""),
    leader: str = Query(default=""),
) -> dict[str, Any]:
    """查询参数风格的可领日期查询，等价于 /devices/{device_code}/available-days。"""
    result = ledger.available_days(device_code, start_date, end_date, team=team, leader=leader)
    if not result.get("ok"):
        raise HTTPException(status_code=404, detail=result.get("message", "设备不存在"))
    return result
