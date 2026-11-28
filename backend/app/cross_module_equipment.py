"""巡护装备领用许可与跨模块数据流的衔接。

需求里的“装备管理领用接口消费巡护装备领用许可”和“库管按同一笔许可核销归还”，
在这里提供跨模块入口：巡护记录 -> 领用许可 -> 装备档案状态 -> 归还核销。
"""
from __future__ import annotations

from typing import Any

from app.equipment_access import ledger
from app.store import store


def issue_permit_for_patrol(
    patrol_id: int,
    device_code: str,
    start: Any,
    end: Any,
    *,
    team: str = "",
    leader: str = "",
) -> dict[str, Any]:
    """为巡护记录开一份装备领用许可；巡护记录的巡护人员作为默认领队。"""
    patrol = store.find("patrol_record", patrol_id)
    if not patrol:
        return {"error": f"巡护记录 {patrol_id} 不存在"}
    result = ledger.create_permit(
        device_code, start, end,
        team=team or str(patrol.get("巡护路线", "")),
        leader=leader or str(patrol.get("巡护人员", "")),
        purpose=f"巡护记录 #{patrol_id} 装备领用",
        note=str(patrol.get("备注说明", "")),
    )
    if not result.get("ok"):
        return {"error": result.get("message", "许可创建失败"), **result}
    permit = result["permit"]
    patrol["装备领用许可"] = permit["permit_no"]
    return {"created": True, "permit": permit, "patrol_id": patrol_id}


def checkout_for_patrol(patrol_id: int, permit_id: int, **kwargs: Any) -> dict[str, Any]:
    """巡护出发时签出装备：领用许可必须属于同一台设备。"""
    patrol = store.find("patrol_record", patrol_id)
    if not patrol:
        return {"error": f"巡护记录 {patrol_id} 不存在"}
    permit = ledger.get_permit(permit_id)
    if not permit:
        return {"error": f"领用许可 {permit_id} 不存在"}
    result = ledger.checkout(permit_id, **kwargs)
    if result.get("ok"):
        patrol["装备领用状态"] = "已领用"
        patrol["实际占用日期"] = f"{result['checkout']['start']} 至 {result['checkout']['end']}"
    return result


def return_for_patrol(patrol_id: int, permit_id: int, **kwargs: Any) -> dict[str, Any]:
    """巡护结束归还：库管按同一笔许可核销，巡护记录同步占用日期。"""
    patrol = store.find("patrol_record", patrol_id)
    if not patrol:
        return {"error": f"巡护记录 {patrol_id} 不存在"}
    result = ledger.record_return(permit_id=permit_id, **kwargs)
    if result.get("ok"):
        patrol["装备领用状态"] = "已归还"
        record = result.get("record") or {}
        patrol["核销日期"] = f"{record.get('writeoff_start', '')} 至 {record.get('writeoff_end', '')}"
    return result
