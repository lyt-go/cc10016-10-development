"""巡护装备领用许可领域：设备可领日期查询、许可、预约回执、领用签出与归还核销。

这个模块把装备管理（equipment_mgmt）和巡护排班之间的时间占用统一起来：

* 部署/计划：同一台定位器可以登记多段部署（例如早班 08:00-12:00）。
* 巡护装备领用许可：领队只能为自己负责的队伍申领，不能占用救护组已确认的出勤。
* 预约回执：可给出有兑现责任的“保障”，也可给出尚未承诺的“候选”；实际签出仍要
  通过归还状态和时间冲突检查。
* 领用签出：装备管理的领用接口消费许可，记录实际占用日期；同一许可重复提交幂等。
* 归还核销：库管按同一笔许可核销；审核过的历史领用按当时承诺的日期核销，但设备
  的可再次领用时间以实际归还时间为准。

时间区间统一按半开区间 [start, end) 处理：两段计划在端点相接（08:00-12:00 与
12:00-14:00）不算重叠；11:30 开始的领用会与 08:00-12:00 的计划重叠。
"""
from __future__ import annotations

import re
import threading
from datetime import date, datetime, time, timedelta
from typing import Any, Iterable

from app.store import store

# ---------------------------------------------------------------------------
# 通用时间工具
# ---------------------------------------------------------------------------

_DATE_ONLY_RE = re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}$")
_TIME_ONLY_RE = re.compile(r"^(\d{1,2})(?::(\d{1,2}))?(?::(\d{1,2}))?$|^(\d{1,2})时(?:(\d{1,2})分?)?$")
_CN_TIME_RE = re.compile(r"^(\d{1,2})时(?:(\d{1,2})分?)?$")


def _as_datetime(value: Any, *, end: bool = False, base_date: date | None = None) -> datetime:
    """把多种常见写法解析成不带时区的 datetime。

    支持 ISO（2026-09-01T08:00）、空格分隔、斜杠日期、纯日期（结束日期按当天
    23:59:59.999999 处理）、纯时间（08:00 / 8时 / 8时30分，默认落在 base_date）。
    """
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time(23, 59, 59, 999999) if end else time.min)
    if value is None:
        raise ValueError("时间不能为空")
    raw = str(value).strip()
    if not raw:
        raise ValueError("时间不能为空")

    # 中文时间：8时 / 8时30分
    match = _CN_TIME_RE.match(raw)
    if match:
        hour = int(match.group(1))
        minute = int(match.group(2) or 0)
        day = base_date or date.today()
        return datetime.combine(day, time(hour, minute))

    # 纯时间：08:00 / 8:00:00
    if ":" in raw and not any(ch in raw for ch in ("-", "/", "T", " ")):
        match = _TIME_ONLY_RE.match(raw)
        if match:
            hour = int(match.group(1) or match.group(4) or 0)
            minute = int(match.group(2) or match.group(5) or 0)
            day = base_date or date.today()
            return datetime.combine(day, time(hour, minute))

    if _DATE_ONLY_RE.match(raw):
        day = datetime.strptime(raw.replace("/", "-"), "%Y-%m-%d").date()
        return datetime.combine(day, time(23, 59, 59, 999999) if end else time.min)

    normalized = raw.replace("/", "-").replace("Z", "+00:00")
    if " " in normalized and "T" not in normalized:
        normalized = normalized.replace(" ", "T", 1)
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:  # pragma: no cover - 错误分支由调用方断言
        raise ValueError(f"无法识别的时间格式：{raw}") from exc
    if parsed.tzinfo is not None:
        parsed = parsed.replace(tzinfo=None)
    return parsed


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="minutes")


def _parse_iso(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        return _as_datetime(value)
    except ValueError:
        return None


def _overlaps(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
    """半开区间重叠判断：首尾相接不算重叠。"""
    return a_start < b_end and b_start < a_end


def _contains_time(team: Any) -> bool:
    return "救护" in str(team or "")


def _free_windows(
    start: datetime,
    end: datetime,
    conflicts: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """从 [start, end) 中减去所有占用窗口，返回剩余的可领时段。"""
    busy = []
    for conflict in conflicts:
        c_start = _parse_iso(conflict.get("start"))
        c_end = _parse_iso(conflict.get("end"))
        if not c_start or not c_end:
            continue
        busy.append((max(start, c_start), min(end, c_end)))
    busy.sort()
    free: list[tuple[datetime, datetime]] = []
    cursor = start
    for b_start, b_end in busy:
        if b_end <= cursor:
            continue
        if b_start > cursor:
            free.append((cursor, min(b_start, end)))
        cursor = max(cursor, b_end)
        if cursor >= end:
            break
    if cursor < end:
        free.append((cursor, end))
    return [
        {"start": _iso(f_start), "end": _iso(f_end)}
        for f_start, f_end in free
        if f_end > f_start
    ]



# ---------------------------------------------------------------------------
# 账本
# ---------------------------------------------------------------------------


class EquipmentAccessLedger:
    """内存账本：部署、许可、领用、预约、回执、审计事件。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.deployments: list[dict[str, Any]] = []
            self.permits: list[dict[str, Any]] = []
            self.checkouts: list[dict[str, Any]] = []
            self.reservations: list[dict[str, Any]] = []
            self.receipts: list[dict[str, Any]] = []
            self.devices: dict[str, dict[str, Any]] = {}
            self.leader_teams: dict[str, set[str]] = {}
            self._sequences = {
                "deployment": 0,
                "permit": 0,
                "checkout": 0,
                "reservation": 0,
                "receipt": 0,
            }
            self._idempotency: dict[str, dict[str, Any]] = {}
            self._audit: list[dict[str, Any]] = []
            self.events: list[dict[str, Any]] = self._audit

    # -- 内部辅助 ---------------------------------------------------------
    def _next_id(self, kind: str) -> int:
        self._sequences[kind] += 1
        return self._sequences[kind]

    def _remember(self, key: str | None, value: dict[str, Any]) -> None:
        if key:
            self._idempotency[key] = value

    def _recall(self, key: str | None) -> dict[str, Any] | None:
        if not key:
            return None
        return self._idempotency.get(key)

    def _event(self, action: str, payload: dict[str, Any]) -> None:
        self._audit.append({
            "at": datetime.now().isoformat(timespec="seconds"),
            "action": action,
            **payload,
        })

    def register_device(
        self,
        device_code: str,
        *,
        status: str = "在库",
        name: str = "",
        category: str = "定位器",
    ) -> dict[str, Any]:
        """登记/更新账本中的虚拟设备（没有装备档案时使用）。"""
        code = str(device_code).strip()
        if not code:
            raise ValueError("设备编号不能为空")
        record = self.devices.setdefault(code, {})
        record.update({
            "device_code": code,
            "status": status,
            "name": name or record.get("name") or code,
            "category": category,
        })
        return dict(record)

    def set_leader_teams(self, leader: str, teams: Iterable[str]) -> dict[str, Any]:
        self.leader_teams[str(leader)] = {str(team) for team in teams}
        return {"leader": leader, "teams": sorted(self.leader_teams[str(leader)])}

    # -- 设备解析 ---------------------------------------------------------
    def resolve_device(self, device_code: Any, *, create_virtual: bool = False) -> dict[str, Any] | None:
        code = str(device_code or "").strip()
        if not code:
            return None

        # 1) 装备档案：设备编号 / 装备名称 / id
        for row in store.rows("equipment_mgmt"):
            candidates = {
                str(row.get("设备编号", "")).strip(),
                str(row.get("装备名称", "")).strip(),
                str(row.get("id", "")).strip(),
            }
            if code in candidates:
                return {
                    "module": "equipment_mgmt",
                    "id": row.get("id"),
                    "device_code": str(row.get("设备编号") or row.get("装备名称") or code),
                    "name": str(row.get("装备名称") or code),
                    "category": str(row.get("装备类型") or "装备"),
                    "status": str(row.get("status", "")),
                    "row": row,
                }

        # 2) 追踪设备（定位器）
        for row in store.rows("tracking_device"):
            if str(row.get("设备编号", "")).strip() == code:
                return {
                    "module": "tracking_device",
                    "id": row.get("id"),
                    "device_code": code,
                    "name": str(row.get("设备类型") or code),
                    "category": "定位器",
                    "status": str(row.get("status", "")),
                    "row": row,
                }

        # 3) 账本中的虚拟设备
        virtual = self.devices.get(code)
        if virtual:
            return {
                "module": "equipment_mgmt",
                "id": virtual.get("id"),
                "device_code": code,
                "name": virtual.get("name", code),
                "category": virtual.get("category", "定位器"),
                "status": virtual.get("status", "在库"),
                "row": virtual,
            }

        if create_virtual:
            return self.resolve_device(self.register_device(code)["device_code"])
        return None

    @staticmethod
    def is_under_repair(device: dict[str, Any] | None) -> bool:
        if not device:
            return False
        status = str(device.get("status", ""))
        return any(word in status for word in ("待维修", "维修中", "维修", "停用", "报废"))

    def _set_device_status(self, device_code: str, status: str) -> None:
        device = self.resolve_device(device_code)
        if not device:
            return
        row = device.get("row")
        if isinstance(row, dict):
            row["status"] = status
            row["pending"] = status != "在库"
        virtual = self.devices.get(str(device_code))
        if virtual:
            virtual["status"] = status

    def _device_status(self, device_code: str) -> str:
        device = self.resolve_device(device_code)
        if not device:
            return "未知"
        if self.is_under_repair(device):
            return "待维修"
        return str(device.get("status") or "在库")

    # -- 队伍权限 ---------------------------------------------------------
    def is_rescue_leader(self, leader: str) -> bool:
        leader = str(leader or "")
        if "救护" in leader:
            return True
        if any("救护" in team for team in self.leader_teams.get(leader, set())):
            return True
        # 已登记为救护组出勤的领队，视为救护组负责人。
        for record in (*self.deployments, *self.permits):
            if record.get("leader") == leader and _contains_time(record.get("team")):
                return True
        return False

    def can_claim_team(self, leader: str, team: str) -> tuple[bool, str]:
        leader = str(leader or "").strip()
        team = str(team or "").strip()
        if not leader:
            return False, "领队不能为空"
        if not team:
            return False, "队伍不能为空"
        if _contains_time(team):
            if not self.is_rescue_leader(leader):
                return False, "救护组时段只能由救护组负责人申领，其他领队不能挤占"
            return True, ""

        # 1) 显式登记过负责队伍的领队，以其负责范围为唯一依据。
        managed = self.leader_teams.get(leader)
        if managed is not None:
            if team not in managed:
                return False, f"领队 {leader} 不负责队伍 {team}，只能申领自己负责的时段"
            return True, ""

        # 2) 队伍已有明确领队时，只有该领队可以申领。
        for record in (*self.deployments, *self.permits):
            if str(record.get("team", "")) != team:
                continue
            record_leader = str(record.get("leader", "")).strip()
            if record_leader and record_leader != leader:
                return False, f"队伍 {team} 由领队 {record_leader} 负责，{leader} 不能申领"

        # 3) 领队已有负责的队伍时，不能越界申领其他队伍。
        known_teams = {
            str(record.get("team", ""))
            for record in (*self.deployments, *self.permits)
            if str(record.get("leader", "")).strip() == leader
            and str(record.get("team", "")).strip()
            and not _contains_time(record.get("team"))
        }
        if known_teams and team not in known_teams:
            return False, f"领队 {leader} 只负责 {'、'.join(sorted(known_teams))}，不能申领 {team}"
        return True, ""

    # -- 查询辅助 ---------------------------------------------------------
    def _record_window(self, record: dict[str, Any]) -> tuple[datetime, datetime] | None:
        start = _parse_iso(record.get("actual_start") or record.get("start") or record.get("planned_start"))
        # 实际归还优先：早班提前交回后，11:30 的晚班就能领用。
        end = _parse_iso(
            record.get("actual_end")
            or record.get("actual_return")
            or record.get("planned_end")
            or record.get("end")
        )
        if not start or not end:
            return None
        return start, end

    @staticmethod
    def _active(record: dict[str, Any]) -> bool:
        # 已归还/已核销的记录仍然占用到实际归还时刻，只按时间窗口判断冲突。
        return str(record.get("status", "")) not in {
            "已取消", "已失效", "已撤销", "已过期",
        }

    @staticmethod
    def _is_rescue_record(record: dict[str, Any]) -> bool:
        return bool(record.get("rescue")) or _contains_time(record.get("team")) or _contains_time(record.get("role"))

    def _collect_conflicts(
        self,
        device_code: str,
        start: datetime,
        end: datetime,
        *,
        ignore_checkout_id: int | None = None,
        ignore_permit_id: int | None = None,
        requesting_team: str = "",
    ) -> list[dict[str, Any]]:
        conflicts: list[dict[str, Any]] = []

        def add(kind: str, source: dict[str, Any], window: tuple[datetime, datetime], *, hard: bool, detail: str = "") -> None:
            conflicts.append({
                "kind": kind,
                "source": source.get("kind", kind),
                "source_id": source.get("id"),
                "team": source.get("team", ""),
                "leader": source.get("leader", ""),
                "start": _iso(window[0]),
                "end": _iso(window[1]),
                "hard": hard,
                "detail": detail or f"{kind}占用",
            })

        # 1) 有效领用（未归还的实际占用）及历史领用签名
        for checkout in self.checkouts:
            if checkout.get("device_code") != device_code:
                continue
            if not self._active(checkout) or checkout.get("id") == ignore_checkout_id:
                continue
            window = self._record_window(checkout)
            if window and _overlaps(start, end, *window):
                # 已经归还的历史领用仍以实际归还时间释放设备；核销日期用于账务。
                add("有效领用", checkout, window, hard=True,
                    detail=f"设备已在 {checkout.get('permit_no', '许可')} 中领用且尚未归还")

        # 2) 部署/排班计划；有实际归还时间的按实际归还释放
        for deployment in self.deployments:
            if deployment.get("device_code") != device_code:
                continue
            if not self._active(deployment):
                continue
            window = self._record_window(deployment)
            if not window or not _overlaps(start, end, *window):
                continue
            rescue = self._is_rescue_record(deployment)
            rescue_confirmed = str(deployment.get("status", "")) in {"", "有效", "已确认", "已审核", "已出勤"}
            if rescue and not _contains_time(requesting_team):
                add("救护出勤", deployment, window, hard=rescue_confirmed,
                    detail="与救护组已确认的出勤冲突，不能挤占" if rescue_confirmed
                    else "与救护组计划出勤冲突，需确认后再安排")
            elif deployment.get("actual_end"):
                # 已有实际归还时间：历史占用已确定，和新领用冲突就是硬冲突。
                add("部署回交", deployment, window, hard=True,
                    detail="该时段已有实际占用/回交记录")
            else:
                add("部署计划", deployment, window, hard=False,
                    detail="计划占用，设备可能提前交回")

        # 3) 已经确认的许可（尚未签出）
        for permit in self.permits:
            if permit.get("device_code") != device_code:
                continue
            if permit.get("id") == ignore_permit_id:
                continue
            if not self._active(permit):
                continue
            if str(permit.get("status")) not in {"已确认", "已审核", "已预约", "已保障"}:
                continue
            window = self._record_window(permit)
            if not window or not _overlaps(start, end, *window):
                continue
            rescue = self._is_rescue_record(permit)
            if rescue and not _contains_time(requesting_team):
                add("救护出勤", permit, window, hard=True,
                    detail="与救护组已确认的出勤冲突，不能挤占")
            else:
                add("已确认许可", permit, window, hard=False,
                    detail="同一设备的另一份确认许可占用该时段")

        # 4) 有兑现责任的保障预约
        for reservation in self.reservations:
            if reservation.get("status") not in {"已保障", "已兑现"}:
                continue
            if ignore_permit_id is not None and reservation.get("permit_id") == ignore_permit_id:
                continue
            window = self._record_window(reservation)
            if window and _overlaps(start, end, *window) and reservation.get("device_code") == device_code:
                add("保障预约", reservation, window, hard=False,
                    detail="已有带兑现责任的保障预约占用该时段")

        return conflicts

    def _alternatives(
        self,
        start: datetime,
        end: datetime,
        *,
        exclude: str,
        team: str = "",
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        codes: set[str] = set()
        for row in store.rows("equipment_mgmt"):
            code = str(row.get("设备编号") or row.get("装备名称") or "").strip()
            if code:
                codes.add(code)
        for row in store.rows("tracking_device"):
            code = str(row.get("设备编号") or "").strip()
            if code:
                codes.add(code)
        codes.update(self.devices)
        alternatives: list[dict[str, Any]] = []
        for code in sorted(codes):
            if code == exclude:
                continue
            device = self.resolve_device(code)
            if not device or self.is_under_repair(device):
                continue
            conflicts = self._collect_conflicts(code, start, end, requesting_team=team)
            if not conflicts:
                alternatives.append({
                    "device_code": code,
                    "name": device.get("name", code),
                    "status": device.get("status", ""),
                })
            if len(alternatives) >= limit:
                break
        return alternatives

    def _receipt(
        self,
        kind: str,
        *,
        status: str,
        device_code: str = "",
        permit_id: int | None = None,
        checkout_id: int | None = None,
        reservation_id: int | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        team: str = "",
        leader: str = "",
        candidate: dict[str, Any] | None = None,
        guarantee: dict[str, Any] | None = None,
        conflicts: list[dict[str, Any]] | None = None,
        alternatives: list[dict[str, Any]] | None = None,
        message: str = "",
    ) -> dict[str, Any]:
        receipt_id = f"RCPT-{self._next_id('receipt'):06d}"
        actions: list[str] = []
        if status in {"候选", "需更换", "待归还"}:
            actions = ["继续领用", "接办更换"]
        elif status == "可领用":
            actions = ["继续领用"]
        elif status == "已领用":
            actions = ["归还核销"]
        receipt = {
            "receipt_id": receipt_id,
            "kind": kind,
            "status": status,
            "device_code": device_code,
            "permit_id": permit_id,
            "checkout_id": checkout_id,
            "reservation_id": reservation_id,
            "start": _iso(start) if start else "",
            "end": _iso(end) if end else "",
            "team": team,
            "leader": leader,
            "candidate": candidate,
            "guarantee": guarantee,
            "conflicts": conflicts or [],
            "alternatives": alternatives or [],
            "next_actions": actions,
            "message": message,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        self.receipts.append(receipt)
        return dict(receipt)

    def _update_receipt(self, receipt_id: str | None, **values: Any) -> dict[str, Any] | None:
        if not receipt_id:
            return None
        for receipt in self.receipts:
            if receipt.get("receipt_id") == receipt_id:
                receipt.update(values)
                receipt["updated_at"] = datetime.now().isoformat(timespec="seconds")
                return dict(receipt)
        return None

    # ------------------------------------------------------------------
    # 部署 / 计划
    # ------------------------------------------------------------------
    def register_deployment(
        self,
        device_code: str,
        start: Any,
        end: Any,
        *,
        team: str = "",
        leader: str = "",
        status: str = "有效",
        purpose: str = "部署",
        note: str = "",
        rescue: bool = False,
        promised_start: Any | None = None,
        promised_end: Any | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            device = self.resolve_device(device_code, create_virtual=True)
            if not device:
                return {"ok": False, "message": f"设备 {device_code} 不存在"}
            try:
                start_dt = _as_datetime(start)
                end_dt = _as_datetime(end, end=True, base_date=start_dt.date())
            except ValueError as exc:
                return {"ok": False, "message": str(exc)}
            if end_dt <= start_dt:
                return {"ok": False, "message": "部署结束时间必须晚于开始时间"}

            deployment = {
                "id": self._next_id("deployment"),
                "kind": "deployment",
                "device_code": device["device_code"],
                "team": str(team),
                "leader": str(leader),
                "start": _iso(start_dt),
                "end": _iso(end_dt),
                "actual_start": _iso(start_dt),
                "actual_end": "",
                "status": status,
                "purpose": purpose,
                "note": note,
                "rescue": bool(rescue or _contains_time(team)),
                "promised_start": _iso(_as_datetime(promised_start) if promised_start else start_dt),
                "promised_end": _iso(_as_datetime(promised_end, end=True) if promised_end else end_dt),
                "created_at": datetime.now().isoformat(timespec="seconds"),
            }
            self.deployments.append(deployment)
            self._event("登记部署", {"deployment_id": deployment["id"], "device_code": deployment["device_code"]})
            return {
                "ok": True,
                "deployment": dict(deployment),
                "device_status": self._device_status(deployment["device_code"]),
                "message": "部署已登记",
            }

    def list_deployments(self, device_code: str | None = None) -> list[dict[str, Any]]:
        rows = list(self.deployments)
        if device_code:
            rows = [row for row in rows if row.get("device_code") == device_code]
        return [dict(row) for row in rows]

    def record_actual_return(
        self,
        *,
        deployment_id: int | None = None,
        checkout_id: int | None = None,
        permit_id: int | None = None,
        device_code: str | None = None,
        returned_at: Any | None = None,
        operator: str = "",
    ) -> dict[str, Any]:
        """登记实际归还/交回时间。

        部署交回只更新实际归还时间；领用归还走核销逻辑。也可以只给设备编号和归还
        时间，系统会结束该设备当前最早的一段有效部署/领用。
        """
        with self._lock:
            target: dict[str, Any] | None = None
            kind = ""
            if checkout_id is not None:
                target = next((row for row in self.checkouts if row.get("id") == checkout_id), None)
                kind = "checkout"
            elif permit_id is not None:
                target = next((row for row in self.checkouts if row.get("permit_id") == permit_id), None)
                kind = "checkout"
            elif deployment_id is not None:
                target = next((row for row in self.deployments if row.get("id") == deployment_id), None)
                kind = "deployment"
            elif device_code:
                candidates = [
                    row for row in self.deployments
                    if row.get("device_code") == device_code and self._active(row) and not row.get("actual_end")
                ] + [
                    row for row in self.checkouts
                    if row.get("device_code") == device_code and self._active(row) and not row.get("actual_end")
                ]
                candidates.sort(key=lambda row: str(row.get("actual_start") or row.get("start") or ""))
                target = candidates[0] if candidates else None
                kind = (target or {}).get("kind", "")

            if target is None:
                return {"ok": False, "message": "未找到需要登记归还的部署或领用"}
            return self._record_return_target(target, kind, returned_at=returned_at, operator=operator)

    def _record_return_target(
        self,
        target: dict[str, Any],
        kind: str,
        *,
        returned_at: Any | None,
        operator: str,
        use_promised: bool = True,
    ) -> dict[str, Any]:
        start = _parse_iso(target.get("actual_start") or target.get("start"))
        try:
            returned = _as_datetime(returned_at, base_date=start.date() if start else None) if returned_at else datetime.now()
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        if start and returned < start:
            return {"ok": False, "message": "实际归还时间不能早于开始时间"}

        target["actual_end"] = _iso(returned)
        target["returned_at"] = _iso(returned)
        target["returned_by"] = operator
        if kind == "checkout":
            target["status"] = "已核销"
            # 审核过的历史领用：核销区间按签出时承诺的日期锁定。
            target["writeoff_start"] = target.get("promised_start") or target.get("start")
            target["writeoff_end"] = target.get("promised_end") or target.get("end")
            target["writeoff_basis"] = "approved_promised_dates" if use_promised else "actual_return"
            permit = next((row for row in self.permits if row.get("id") == target.get("permit_id")), None)
            if permit:
                permit["status"] = "已归还"
                permit["actual_end"] = _iso(returned)
                permit["returned_at"] = _iso(returned)
            self._set_device_status(str(target.get("device_code", "")), "在库")
            receipt = self._update_receipt(
                target.get("receipt_id"),
                status="已归还",
                next_actions=[],
                message="归还已按同一笔领用许可核销",
            )
        else:
            target["status"] = "已交回"
            receipt = self._receipt(
                "deployment_return",
                status="已交回",
                device_code=str(target.get("device_code", "")),
                start=start,
                end=returned,
                team=str(target.get("team", "")),
                leader=str(target.get("leader", "")),
                message="部署已实际交回，设备可释放给后续领用",
            )
        self._event("登记归还", {"kind": kind, "id": target.get("id"), "returned_at": _iso(returned)})
        return {
            "ok": True,
            "kind": kind,
            "id": target.get("id"),
            "record": dict(target),
            "receipt": receipt,
            "device_status": self._device_status(str(target.get("device_code", ""))),
            "message": "归还已登记",
        }

    # ------------------------------------------------------------------
    # 可领日期 / 可领设备查询
    # ------------------------------------------------------------------
    def check_availability(
        self,
        device_code: str,
        start: Any,
        end: Any,
        *,
        team: str = "",
        leader: str = "",
        issue_receipt: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            device = self.resolve_device(device_code)
            if not device:
                return {"ok": False, "available": False, "message": f"设备 {device_code} 不存在"}
            try:
                start_dt = _as_datetime(start)
                end_dt = _as_datetime(end, end=True, base_date=start_dt.date())
            except ValueError as exc:
                return {"ok": False, "available": False, "message": str(exc)}
            if end_dt <= start_dt:
                return {"ok": False, "available": False, "message": "结束时间必须晚于开始时间"}

            # 查询是只读操作：队伍归属在真正申领/领用时才校验。
            if self.is_under_repair(device):
                alternatives = self._alternatives(start_dt, end_dt, exclude=device["device_code"], team=team)
                receipt = self._receipt(
                    "availability",
                    status="不可领用",
                    device_code=device["device_code"],
                    start=start_dt,
                    end=end_dt,
                    team=team,
                    leader=leader,
                    alternatives=alternatives,
                    message="设备待维修，即使日期空闲也不能从装备库领出",
                ) if issue_receipt else None
                return {
                    "ok": True,
                    "available": False,
                    "blocked": True,
                    "code": "EQUIPMENT_UNDER_REPAIR",
                    "device_code": device["device_code"],
                    "device_status": device.get("status"),
                    "message": "设备待维修，不能领出",
                    "alternatives": alternatives,
                    "receipt": receipt,
                }

            conflicts = self._collect_conflicts(
                device["device_code"], start_dt, end_dt, requesting_team=team)
            hard = [item for item in conflicts if item["hard"]]
            soft = [item for item in conflicts if not item["hard"]]
            alternatives = self._alternatives(start_dt, end_dt, exclude=device["device_code"], team=team) if conflicts else []
            if not conflicts:
                status = "可领用"
                message = "该时段设备可领用"
            elif hard:
                status = "需更换"
                message = "该时段与已确认占用冲突，暂不能领用"
            else:
                status = "候选"
                message = "该时段仅有计划占用，可作为候选等待前序实际归还"
            receipt = self._receipt(
                "availability",
                status=status,
                device_code=device["device_code"],
                start=start_dt,
                end=end_dt,
                team=team,
                leader=leader,
                candidate={"status": "candidate", "committed": False, "note": message} if status == "候选" else None,
                conflicts=conflicts,
                alternatives=alternatives,
                message=message,
            ) if issue_receipt else None
            return {
                "ok": True,
                "available": not conflicts,
                "candidate": bool(soft and not hard),
                "blocked": bool(hard),
                "device_code": device["device_code"],
                "device_status": device.get("status"),
                "start": _iso(start_dt),
                "end": _iso(end_dt),
                "conflicts": conflicts,
                "alternatives": alternatives,
                "receipt": receipt,
                "message": message,
            }

    def available_days(
        self,
        device_code: str,
        start_date: Any,
        end_date: Any,
        *,
        team: str = "",
        leader: str = "",
        daily_start: Any = "08:00",
        daily_end: Any = "18:00",
    ) -> dict[str, Any]:
        with self._lock:
            device = self.resolve_device(device_code)
            if not device:
                return {"ok": False, "message": f"设备 {device_code} 不存在"}
            try:
                first = _as_datetime(start_date).date()
                last = _as_datetime(end_date, end=True).date()
            except ValueError as exc:
                return {"ok": False, "message": str(exc)}
            if last < first:
                return {"ok": False, "message": "结束日期不能早于开始日期"}
            days: list[dict[str, Any]] = []
            available_dates: list[str] = []
            partial_dates: list[str] = []
            cursor = first
            while cursor <= last and len(days) < 370:
                day_start = datetime.combine(cursor, _as_datetime(daily_start).time())
                day_end = datetime.combine(cursor, _as_datetime(daily_end).time())
                if day_end <= day_start:
                    day_end += timedelta(days=1)
                if self.is_under_repair(device):
                    available = False
                    conflicts = [{"kind": "待维修", "hard": True,
                                  "start": _iso(day_start), "end": _iso(day_end),
                                  "detail": "设备待维修，不能领出"}]
                    free_windows: list[dict[str, str]] = []
                else:
                    conflicts = self._collect_conflicts(device["device_code"], day_start, day_end, requesting_team=team)
                    available = not conflicts
                    free_windows = _free_windows(day_start, day_end, conflicts)
                if available:
                    available_dates.append(cursor.isoformat())
                elif free_windows:
                    partial_dates.append(cursor.isoformat())
                days.append({
                    "date": cursor.isoformat(),
                    "available": available,
                    "lendable": available or bool(free_windows),
                    "window": {"start": _iso(day_start), "end": _iso(day_end)},
                    "free_windows": free_windows,
                    "conflicts": conflicts,
                })
                cursor += timedelta(days=1)
            return {
                "ok": True,
                "device_code": device["device_code"],
                "device_status": device.get("status"),
                "available_dates": available_dates,
                "partial_dates": partial_dates,
                "available": bool(available_dates or partial_dates),
                "days": days,
                "message": "可领日期查询完成" if available_dates else "所选日期内没有可领时段",
            }

    def available_devices(
        self,
        start: Any,
        end: Any,
        *,
        team: str = "",
        leader: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            try:
                start_dt = _as_datetime(start)
                end_dt = _as_datetime(end, end=True, base_date=start_dt.date())
            except ValueError as exc:
                return {"ok": False, "message": str(exc)}
            if end_dt <= start_dt:
                return {"ok": False, "message": "结束时间必须晚于开始时间"}
            codes: set[str] = set()
            for row in store.rows("equipment_mgmt"):
                code = str(row.get("设备编号") or row.get("装备名称") or "").strip()
                if code:
                    codes.add(code)
            for row in store.rows("tracking_device"):
                code = str(row.get("设备编号") or "").strip()
                if code:
                    codes.add(code)
            codes.update(self.devices)
            devices: list[dict[str, Any]] = []
            for code in sorted(codes):
                device = self.resolve_device(code)
                if not device:
                    continue
                reason = ""
                if self.is_under_repair(device):
                    available = False
                    reason = "待维修"
                else:
                    conflicts = self._collect_conflicts(code, start_dt, end_dt, requesting_team=team)
                    available = not conflicts
                    reason = "占用" if conflicts else ""
                devices.append({
                    "device_code": device["device_code"],
                    "name": device.get("name", code),
                    "status": device.get("status", ""),
                    "available": available,
                    "reason": reason,
                })
            return {
                "ok": True,
                "start": _iso(start_dt),
                "end": _iso(end_dt),
                "devices": devices,
                "available_devices": [item["device_code"] for item in devices if item["available"]],
                "message": "可领设备查询完成",
            }

    # ------------------------------------------------------------------
    # 许可
    # ------------------------------------------------------------------
    def create_permit(
        self,
        device_code: str,
        start: Any,
        end: Any,
        *,
        team: str = "",
        leader: str = "",
        purpose: str = "巡护装备领用",
        note: str = "",
        permit_no: str = "",
        idempotency_key: str = "",
        status: str = "草稿",
    ) -> dict[str, Any]:
        with self._lock:
            existing = self._recall(idempotency_key)
            if existing:
                return {"ok": True, "permit": existing, "duplicate": True, "message": "同一许可重复提交，仅第一次生效"}
            device = self.resolve_device(device_code)
            if not device:
                return {"ok": False, "message": f"设备 {device_code} 不存在"}
            try:
                start_dt = _as_datetime(start)
                end_dt = _as_datetime(end, end=True, base_date=start_dt.date())
            except ValueError as exc:
                return {"ok": False, "message": str(exc)}
            if end_dt <= start_dt:
                return {"ok": False, "message": "领用结束时间必须晚于开始时间"}
            allowed, reason = self.can_claim_team(leader, team)
            if not allowed:
                return {"ok": False, "code": "TEAM_FORBIDDEN", "message": reason}

            conflicts = self._collect_conflicts(
                device["device_code"], start_dt, end_dt,
                requesting_team=team,
            )
            rescue_conflicts = [c for c in conflicts if c["kind"] == "救护出勤" and c["hard"]]
            if rescue_conflicts and not _contains_time(team):
                return {
                    "ok": False,
                    "code": "RESCUE_CONFLICT",
                    "message": "该时段为救护组已确认出勤，其他领队不能申领",
                    "conflicts": rescue_conflicts,
                }

            permit_id = self._next_id("permit")
            permit = {
                "id": permit_id,
                "kind": "permit",
                "permit_no": permit_no or f"PP-{permit_id:06d}",
                "device_code": device["device_code"],
                "team": str(team),
                "leader": str(leader),
                "start": _iso(start_dt),
                "end": _iso(end_dt),
                "planned_start": _iso(start_dt),
                "planned_end": _iso(end_dt),
                "actual_start": "",
                "actual_end": "",
                "status": status,
                "purpose": purpose,
                "note": note,
                "rescue": _contains_time(team),
                "checkout_id": None,
                "receipt_id": "",
                "conflicts": conflicts,
                "idempotency_key": idempotency_key or "",
                "created_at": datetime.now().isoformat(timespec="seconds"),
            }
            self.permits.append(permit)
            self._remember(idempotency_key, permit)
            self._event("创建领用许可", {"permit_id": permit_id, "device_code": permit["device_code"]})
            return {"ok": True, "permit": dict(permit), "conflicts": conflicts, "message": "领用许可已创建"}

    def get_permit(self, permit_id: int) -> dict[str, Any] | None:
        return next((dict(row) for row in self.permits if row.get("id") == permit_id), None)

    def list_permits(self, device_code: str | None = None) -> list[dict[str, Any]]:
        rows = list(self.permits)
        if device_code:
            rows = [row for row in rows if row.get("device_code") == device_code]
        return [dict(row) for row in rows]

    def submit_permit(self, permit_id: int, *, idempotency_key: str = "", operator: str = "") -> dict[str, Any]:
        with self._lock:
            permit = next((row for row in self.permits if row.get("id") == permit_id), None)
            if permit is None:
                return {"ok": False, "message": f"领用许可 {permit_id} 不存在"}
            if permit.get("status") not in {"草稿", "候选"}:
                return {
                    "ok": True,
                    "permit": dict(permit),
                    "duplicate": True,
                    "message": f"同一领用许可已提交（当前 {permit.get('status')}），重复提交不再生效",
                }
            if idempotency_key and permit.get("idempotency_key") not in ("", idempotency_key):
                original = self._recall(idempotency_key)
                if original:
                    return {"ok": True, "permit": dict(original), "duplicate": True,
                            "message": "同一许可重复提交，仅第一次生效"}

            allowed, reason = self.can_claim_team(str(permit.get("leader", "")), str(permit.get("team", "")))
            if not allowed:
                return {"ok": False, "code": "TEAM_FORBIDDEN", "message": reason}
            start = _parse_iso(permit.get("planned_start"))
            end = _parse_iso(permit.get("planned_end"))
            assert start and end
            conflicts = self._collect_conflicts(
                permit["device_code"], start, end,
                ignore_permit_id=permit["id"], requesting_team=permit.get("team", ""),
            )
            rescue_conflicts = [c for c in conflicts if c["kind"] == "救护出勤" and c["hard"]]
            if rescue_conflicts and not _contains_time(permit.get("team")):
                return {"ok": False, "code": "RESCUE_CONFLICT",
                        "message": "该时段为救护组已确认出勤，其他领队不能申领", "conflicts": rescue_conflicts}
            hard = [c for c in conflicts if c["hard"]]
            soft = [c for c in conflicts if not c["hard"]]
            if hard:
                permit["status"] = "候选"
                permit["conflicts"] = conflicts
                receipt = self._receipt(
                    "permit_submit", status="需更换", device_code=permit["device_code"],
                    permit_id=permit["id"], start=start, end=end,
                    team=permit.get("team", ""), leader=permit.get("leader", ""),
                    conflicts=conflicts,
                    alternatives=self._alternatives(start, end, exclude=permit["device_code"], team=permit.get("team", "")),
                    message="许可已登记为候选，但实际领用受归还与时间冲突限制",
                )
                permit["receipt_id"] = receipt["receipt_id"]
                return {"ok": True, "permit": dict(permit), "receipt": receipt,
                        "candidate": False, "conflicts": conflicts,
                        "message": "许可已登记为候选，暂不能确认领用"}
            if soft:
                permit["status"] = "候选"
                receipt = self._receipt(
                    "permit_submit", status="候选", device_code=permit["device_code"],
                    permit_id=permit["id"], start=start, end=end,
                    team=permit.get("team", ""), leader=permit.get("leader", ""),
                    candidate={"status": "candidate", "committed": False,
                               "note": "计划可能提前交回，先登记为候选"},
                    conflicts=conflicts,
                    message="许可已登记为候选，待前序实际归还后继续领用",
                )
            else:
                permit["status"] = "已确认"
                permit["confirmed_start"] = permit.get("planned_start")
                permit["confirmed_end"] = permit.get("planned_end")
                receipt = self._receipt(
                    "permit_submit", status="可领用", device_code=permit["device_code"],
                    permit_id=permit["id"], start=start, end=end,
                    team=permit.get("team", ""), leader=permit.get("leader", ""),
                    guarantee={"status": "guaranteed", "committed": True,
                               "responsible": permit.get("leader", ""),
                               "permit_id": permit["id"]},
                    message="许可已确认，可按回执继续领用",
                )
            permit["receipt_id"] = receipt["receipt_id"]
            permit["submitted_by"] = operator or permit.get("leader", "")
            self._remember(idempotency_key, permit)
            self._event("提交领用许可", {"permit_id": permit_id, "status": permit["status"]})
            return {"ok": True, "permit": dict(permit), "receipt": receipt,
                    "candidate": permit["status"] == "候选", "conflicts": conflicts,
                    "message": "领用许可已提交"}

    def approve_permit(self, permit_id: int, *, operator: str = "", promised_start: Any | None = None,
                       promised_end: Any | None = None) -> dict[str, Any]:
        """审核通过并锁定承诺日期；后续归还按这里的日期核销。"""
        with self._lock:
            permit = next((row for row in self.permits if row.get("id") == permit_id), None)
            if permit is None:
                return {"ok": False, "message": f"领用许可 {permit_id} 不存在"}
            start = _parse_iso(promised_start) if promised_start else _parse_iso(permit.get("planned_start"))
            end = _parse_iso(promised_end) if promised_end else _parse_iso(permit.get("planned_end"))
            if not start or not end or end <= start:
                return {"ok": False, "message": "承诺开始/结束时间不合法"}
            permit["status"] = "已审核"
            permit["reviewed"] = True
            permit["reviewed_by"] = operator
            permit["reviewed_at"] = datetime.now().isoformat(timespec="seconds")
            permit["promised_start"] = _iso(start)
            permit["promised_end"] = _iso(end)
            # 审核后的历史领用按当时承诺的日期核销：已签出的领用同步锁定。
            for checkout in self.checkouts:
                if checkout.get("permit_id") == permit_id:
                    checkout["promised_start"] = permit["promised_start"]
                    checkout["promised_end"] = permit["promised_end"]
            self._event("审核领用许可", {"permit_id": permit_id})
            return {"ok": True, "permit": dict(permit), "message": "领用许可已审核，承诺日期已锁定"}

    # ------------------------------------------------------------------
    # 预约 / 回执
    # ------------------------------------------------------------------
    def create_reservation(
        self,
        device_code: str,
        start: Any,
        end: Any,
        *,
        team: str = "",
        leader: str = "",
        mode: str = "auto",
        responsible: str = "",
        permit_id: int | None = None,
        idempotency_key: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        """登记预约。

        mode="guarantee"/"保障"：登记一份有明确兑现责任的保障（responsible 必填或
        默认为领队），会对其他保障预约形成占用。
        mode="candidate"/"候选"/"auto"：返回尚未承诺的候选结果，不阻断其他预约。
        """
        with self._lock:
            existing = self._recall(idempotency_key)
            if existing:
                return {"ok": True, "reservation": existing, "duplicate": True,
                        "message": "同一预约重复提交，仅第一次生效"}
            device = self.resolve_device(device_code)
            if not device:
                return {"ok": False, "message": f"设备 {device_code} 不存在"}
            try:
                start_dt = _as_datetime(start)
                end_dt = _as_datetime(end, end=True, base_date=start_dt.date())
            except ValueError as exc:
                return {"ok": False, "message": str(exc)}
            if end_dt <= start_dt:
                return {"ok": False, "message": "预约结束时间必须晚于开始时间"}
            allowed, reason = self.can_claim_team(leader, team)
            if not allowed:
                return {"ok": False, "code": "TEAM_FORBIDDEN", "message": reason}
            if self.is_under_repair(device):
                return {"ok": False, "code": "EQUIPMENT_UNDER_REPAIR",
                        "message": "设备待维修，不能预约领用"}

            conflicts = self._collect_conflicts(
                device["device_code"], start_dt, end_dt,
                ignore_permit_id=permit_id, requesting_team=team,
            )
            rescue_conflicts = [c for c in conflicts if c["kind"] == "救护出勤" and c["hard"]]
            if rescue_conflicts and not _contains_time(team):
                return {"ok": False, "code": "RESCUE_CONFLICT",
                        "message": "该时段为救护组已确认出勤，不能预约", "conflicts": rescue_conflicts}

            normalized = str(mode or "auto").strip().lower()
            want_guarantee = normalized in {"guarantee", "保障", "承诺", "commit", "committed"}
            hard = [c for c in conflicts if c["hard"]]
            # 有明确兑现责任、且没有硬冲突时，才登记为保障；否则退化为候选。
            if want_guarantee and not hard:
                guarantee = True
            elif want_guarantee:
                guarantee = False
            elif normalized in {"candidate", "候选", "auto"}:
                guarantee = False
            else:
                guarantee = False
            downgraded = want_guarantee and not guarantee

            reservation_id = self._next_id("reservation")
            reservation = {
                "id": reservation_id,
                "kind": "reservation",
                "device_code": device["device_code"],
                "team": str(team),
                "leader": str(leader),
                "start": _iso(start_dt),
                "end": _iso(end_dt),
                "mode": "保障" if guarantee else "候选",
                "responsible": (responsible or leader) if guarantee else "",
                "committed": guarantee,
                "status": "已保障" if guarantee else "候选",
                "permit_id": permit_id,
                "conflicts": conflicts,
                "alternatives": [],
                "idempotency_key": idempotency_key or "",
                "note": note,
                "created_at": datetime.now().isoformat(timespec="seconds"),
            }
            if guarantee:
                reservation["guarantee"] = {
                    "status": "guaranteed",
                    "committed": True,
                    "responsible": reservation["responsible"],
                }
                candidate = None
            else:
                reservation["candidate"] = {"status": "candidate", "committed": False,
                                            "note": "尚未承诺，实际领用仍受归还与时间冲突限制"}
                candidate = dict(reservation["candidate"])
                reservation["alternatives"] = self._alternatives(
                    start_dt, end_dt, exclude=device["device_code"], team=team)
            self.reservations.append(reservation)
            self._remember(idempotency_key, reservation)
            if permit_id:
                permit = next((row for row in self.permits if row.get("id") == permit_id), None)
                if permit and str(permit.get("status")) not in {"已领用", "已归还", "已核销"}:
                    permit["status"] = "已保障" if guarantee else "候选"
                    permit["reservation_id"] = reservation_id
            receipt = self._receipt(
                "reservation",
                status="已保障" if guarantee else "候选",
                device_code=device["device_code"],
                permit_id=permit_id,
                reservation_id=reservation_id,
                start=start_dt,
                end=end_dt,
                team=team,
                leader=leader,
                candidate=candidate,
                guarantee=reservation.get("guarantee"),
                conflicts=conflicts,
                alternatives=reservation["alternatives"],
                message=(
                    "预约已登记为保障"
                    if guarantee
                    else (
                        "存在未兑现的时间冲突，只能登记为候选，可按回执继续领用或接办更换"
                        if downgraded
                        else "预约已登记为候选，可按回执继续领用或接办更换"
                    )
                ),
            )
            reservation["receipt_id"] = receipt["receipt_id"]
            self._event("登记预约", {"reservation_id": reservation_id, "guarantee": guarantee})
            return {
                "ok": True,
                "reservation": dict(reservation),
                "receipt": receipt,
                "guarantee": reservation.get("guarantee"),
                "candidate": candidate,
                "downgraded": downgraded,
                "conflicts": conflicts,
                "message": receipt["message"],
            }

    def get_receipt(self, receipt_id: str) -> dict[str, Any] | None:
        return next((dict(row) for row in self.receipts if row.get("receipt_id") == receipt_id), None)

    def list_receipts(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.receipts]

    def continue_from_receipt(
        self,
        receipt_id: str,
        *,
        actual_start: Any | None = None,
        actual_end: Any | None = None,
        operator: str = "",
    ) -> dict[str, Any]:
        """晚班按回执继续领用：回执必须对应一份许可/预约。"""
        with self._lock:
            receipt = self.get_receipt(receipt_id)
            if receipt is None:
                return {"ok": False, "message": f"回执 {receipt_id} 不存在"}
            permit_id = receipt.get("permit_id")
            if permit_id is None and receipt.get("reservation_id"):
                reservation = next(
                    (row for row in self.reservations if row.get("id") == receipt["reservation_id"]), None)
                permit_id = (reservation or {}).get("permit_id")
            if permit_id is None:
                # 查询回执没有绑定许可时，先找同一设备/队伍/时段的既有许可；
                # 找不到才补建一份，避免重复领用同一时段。
                existing = next(
                    (
                        row for row in self.permits
                        if row.get("device_code") == receipt.get("device_code")
                        and row.get("team", "") == str(receipt.get("team", ""))
                        and _parse_iso(row.get("planned_start")) == _parse_iso(receipt.get("start"))
                        and _parse_iso(row.get("planned_end")) == _parse_iso(receipt.get("end"))
                        and str(row.get("status")) not in {"已取消", "已失效", "已撤销", "已过期"}
                    ),
                    None,
                )
                if existing is not None:
                    permit_id = existing["id"]
                    receipt["permit_id"] = permit_id
                else:
                    permit_result = self.create_permit(
                        str(receipt.get("device_code", "")),
                        receipt.get("start"),
                        receipt.get("end"),
                        team=str(receipt.get("team", "")),
                        leader=str(receipt.get("leader", "")),
                        purpose="按回执继续领用",
                    )
                    if not permit_result.get("ok"):
                        return permit_result
                    permit_id = permit_result["permit"]["id"]
                    receipt["permit_id"] = permit_id
            result = self.checkout(
                int(permit_id),
                actual_start=actual_start,
                actual_end=actual_end,
                receipt_id=receipt_id,
                operator=operator,
            )
            if result.get("ok"):
                self._update_receipt(
                    receipt_id,
                    status="已领用",
                    checkout_id=(result.get("checkout") or {}).get("id"),
                    next_actions=["归还核销"],
                    message="已按回执继续领用",
                )
            return result

    def accept_replacement(
        self,
        receipt_id: str,
        replacement_device_code: str,
        *,
        actual_start: Any | None = None,
        actual_end: Any | None = None,
        operator: str = "",
    ) -> dict[str, Any]:
        """晚班接办更换：把回执对应许可改到另一台可用设备后继续领用。"""
        with self._lock:
            receipt = self.get_receipt(receipt_id)
            if receipt is None:
                return {"ok": False, "message": f"回执 {receipt_id} 不存在"}
            replacement = self.resolve_device(replacement_device_code)
            if not replacement:
                return {"ok": False, "message": f"更换设备 {replacement_device_code} 不存在"}
            if self.is_under_repair(replacement):
                return {
                    "ok": False,
                    "code": "EQUIPMENT_UNDER_REPAIR",
                    "message": "更换设备待维修，不能领出",
                    "device_status": replacement.get("status"),
                }
            permit_id = receipt.get("permit_id")
            if permit_id is None:
                permit_result = self.create_permit(
                    replacement["device_code"], receipt.get("start"), receipt.get("end"),
                    team=str(receipt.get("team", "")), leader=str(receipt.get("leader", "")),
                    purpose="按回执接办更换",
                )
                if not permit_result.get("ok"):
                    return permit_result
                permit_id = permit_result["permit"]["id"]
            permit = next((row for row in self.permits if row.get("id") == permit_id), None)
            if permit is None:
                return {"ok": False, "message": "回执关联的许可不存在"}
            old_device = permit.get("device_code")
            permit["device_code"] = replacement["device_code"]
            result = self.checkout(
                int(permit_id),
                actual_start=actual_start,
                actual_end=actual_end,
                receipt_id=receipt_id,
                operator=operator,
            )
            if not result.get("ok"):
                permit["device_code"] = old_device
                return result
            self._update_receipt(
                receipt_id,
                status="已领用",
                device_code=replacement["device_code"],
                checkout_id=(result.get("checkout") or {}).get("id"),
                next_actions=["归还核销"],
                message=f"已接办更换为 {replacement['device_code']} 并继续领用",
            )
            result["replacement"] = {"from": old_device, "to": replacement["device_code"]}
            return result

    # ------------------------------------------------------------------
    # 领用签出
    # ------------------------------------------------------------------
    def checkout(
        self,
        permit_id: int,
        *,
        actual_start: Any | None = None,
        actual_end: Any | None = None,
        receipt_id: str | None = None,
        operator: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        """装备管理的领用接口：消费巡护装备领用许可并签出实际占用日期。

        幂等：同一 permit_id 重复调用只生成一笔有效领用，第二次原样返回第一次结果。
        """
        with self._lock:
            permit = next((row for row in self.permits if row.get("id") == permit_id), None)
            if permit is None:
                return {"ok": False, "message": f"领用许可 {permit_id} 不存在"}

            def replay(existing: dict[str, Any]) -> dict[str, Any]:
                # 重复提交只生效一次：已核销/已交回的许可不能再签出第二笔。
                already_closed = str(existing.get("status")) in {"已核销", "已归还", "已取消", "已撤销"}
                return {
                    "ok": not already_closed,
                    "checkout": dict(existing),
                    "permit": dict(permit),
                    "duplicate": True,
                    "already_closed": already_closed,
                    "code": "ALREADY_CHECKED_OUT" if already_closed else None,
                    "message": (
                        "该领用许可已核销归还，不能重复领用"
                        if already_closed
                        else "同一领用许可重复提交，仅第一次生效"
                    ),
                }

            replayed = self._recall(idempotency_key)
            if replayed is not None:
                return replay(replayed)

            # 同一许可重复提交：直接返回已有的那笔领用，不再生成第二笔。
            existing = next(
                (row for row in self.checkouts if row.get("permit_id") == permit_id), None)
            if existing:
                return replay(existing)

            if str(permit.get("status")) in {"已取消", "已过期"}:
                return {"ok": False, "message": f"领用许可当前状态为{permit.get('status')}，不能领用"}
            allowed, reason = self.can_claim_team(str(permit.get("leader", "")), str(permit.get("team", "")))
            if not allowed:
                return {"ok": False, "code": "TEAM_FORBIDDEN", "message": reason}

            device = self.resolve_device(permit.get("device_code"))
            if not device:
                return {"ok": False, "message": f"设备 {permit.get('device_code')} 不存在"}
            if self.is_under_repair(device):
                return {
                    "ok": False,
                    "code": "EQUIPMENT_UNDER_REPAIR",
                    "message": "设备待维修，即使日期空闲也不能从装备库领出",
                    "device_status": device.get("status"),
                }

            try:
                start = _as_datetime(actual_start) if actual_start else _parse_iso(permit.get("planned_start"))
                end = _as_datetime(actual_end, end=True, base_date=start.date() if start else None) if actual_end else _parse_iso(permit.get("planned_end"))
            except ValueError as exc:
                return {"ok": False, "message": str(exc)}
            if not start or not end:
                return {"ok": False, "message": "许可缺少计划开始/结束时间"}
            if end <= start:
                return {"ok": False, "message": "领用结束时间必须晚于开始时间"}

            conflicts = self._collect_conflicts(
                device["device_code"], start, end,
                ignore_permit_id=permit_id,
                requesting_team=permit.get("team", ""),
            )
            # 同一设备已有有效领用，任何重叠都不允许再发一份。
            overlapping_checkouts = [c for c in conflicts if c["kind"] == "有效领用"]
            if overlapping_checkouts:
                receipt = self._receipt(
                    "checkout_blocked", status="需更换", device_code=device["device_code"],
                    permit_id=permit_id, start=start, end=end,
                    team=permit.get("team", ""), leader=permit.get("leader", ""),
                    conflicts=overlapping_checkouts,
                    alternatives=self._alternatives(start, end, exclude=device["device_code"], team=permit.get("team", "")),
                    message="同一设备的重叠时段不得发两份有效领用",
                )
                permit["receipt_id"] = receipt["receipt_id"]
                return {"ok": False, "code": "CHECKOUT_CONFLICT", "conflicts": overlapping_checkouts,
                        "receipt": receipt,
                        "alternatives": receipt["alternatives"],
                        "message": "同一设备的重叠时段不得发两份有效领用"}
            rescue_conflicts = [c for c in conflicts if c["kind"] == "救护出勤" and c["hard"]]
            if rescue_conflicts and not _contains_time(permit.get("team")):
                return {"ok": False, "code": "RESCUE_CONFLICT",
                        "message": "不能挤占救护组已确认的出勤", "conflicts": rescue_conflicts}
            # 实际确认领用比查询更严格：计划占用、保障预约都视为未兑现，必须等前序
            # 实际归还后才能签出。另一份“已确认但尚未签出”的许可不在这里阻断：
            # 谁先签出谁生效，后一份会被第 1) 类有效领用挡住。
            blocking = [c for c in conflicts if c["kind"] != "已确认许可"]
            if blocking:
                # 前序设备尚未归还/历史占用已确定：登记候选回执，便于晚班继续或更换。
                permit["status"] = "候选"
                receipt = self._receipt(
                    "checkout_blocked", status="需更换" if any(c["hard"] for c in blocking) else "候选",
                    device_code=device["device_code"],
                    permit_id=permit_id, start=start, end=end,
                    team=permit.get("team", ""), leader=permit.get("leader", ""),
                    conflicts=blocking,
                    alternatives=self._alternatives(start, end, exclude=device["device_code"], team=permit.get("team", "")),
                    message="实际确认领用仍受归还与时间冲突限制",
                )
                permit["receipt_id"] = receipt["receipt_id"]
                return {"ok": False, "code": "TIME_CONFLICT", "conflicts": blocking,
                        "receipt": receipt, "alternatives": receipt["alternatives"],
                        "message": "实际确认领用仍受归还与时间冲突限制"}

            checkout_id = self._next_id("checkout")
            checkout = {
                "id": checkout_id,
                "kind": "checkout",
                "permit_id": permit_id,
                "permit_no": permit.get("permit_no", ""),
                "device_code": device["device_code"],
                "team": permit.get("team", ""),
                "leader": permit.get("leader", ""),
                "start": _iso(start),
                "end": _iso(end),
                "planned_start": permit.get("planned_start") or _iso(start),
                "planned_end": permit.get("planned_end") or _iso(end),
                "promised_start": permit.get("promised_start") or permit.get("planned_start") or _iso(start),
                "promised_end": permit.get("promised_end") or permit.get("planned_end") or _iso(end),
                "actual_start": _iso(start),
                "actual_end": _iso(end) if actual_end else "",
                "status": "已核销" if actual_end else "有效",
                "receipt_id": "",
                "checked_out_by": operator or permit.get("leader", ""),
                "checked_out_at": datetime.now().isoformat(timespec="seconds"),
            }
            self.checkouts.append(checkout)
            permit["status"] = "已领用"
            permit["checkout_id"] = checkout_id
            permit["actual_start"] = _iso(start)
            self._set_device_status(device["device_code"], "已领用")
            receipt = self._receipt(
                "checkout", status="已领用", device_code=device["device_code"],
                permit_id=permit_id, checkout_id=checkout_id, start=start, end=end,
                team=permit.get("team", ""), leader=permit.get("leader", ""),
                guarantee={"status": "fulfilled", "committed": True,
                           "responsible": permit.get("leader", "")},
                message="领用已签出，实际占用日期已登记",
            )
            checkout["receipt_id"] = receipt["receipt_id"]
            if receipt_id:
                self._update_receipt(receipt_id, status="已领用", checkout_id=checkout_id,
                                     next_actions=["归还核销"], message="已按回执继续领用")
            self._remember(idempotency_key, checkout)
            self._event("领用签出", {"checkout_id": checkout_id, "permit_id": permit_id,
                                      "device_code": device["device_code"]})
            if actual_end:
                # 直接提交了实际归还时间：立即走核销。
                returned = self._record_return_target(
                    checkout, "checkout", returned_at=actual_end, operator=operator)
                returned["checkout"] = dict(checkout)
                returned["permit"] = dict(permit)
                return returned
            return {
                "ok": True,
                "checkout": dict(checkout),
                "permit": dict(permit),
                "receipt": receipt,
                "duplicate": False,
                "message": "领用已签出",
            }

    def return_checkout(
        self,
        *,
        permit_id: int | None = None,
        checkout_id: int | None = None,
        returned_at: Any | None = None,
        operator: str = "",
        receipt_id: str | None = None,
    ) -> dict[str, Any]:
        """库管按同一笔许可核销归还。重复核销幂等。"""
        with self._lock:
            checkout: dict[str, Any] | None = None
            if checkout_id is not None:
                checkout = next((row for row in self.checkouts if row.get("id") == checkout_id), None)
            elif permit_id is not None:
                checkout = next((row for row in self.checkouts if row.get("permit_id") == permit_id), None)
                if checkout is None:
                    permit = next((row for row in self.permits if row.get("id") == permit_id), None)
                    if permit is None:
                        return {"ok": False, "message": f"领用许可 {permit_id} 不存在"}
                    return {"ok": False, "message": "该许可尚未签出领用，不能核销归还"}
            if checkout is None:
                return {"ok": False, "message": "未找到对应的领用记录"}
            if str(checkout.get("status")) in {"已核销", "已归还"}:
                return {
                    "ok": True,
                    "checkout": dict(checkout),
                    "duplicate": True,
                    "message": "同一笔领用许可已核销，重复归还只生效一次",
                }
            result = self._record_return_target(
                checkout, "checkout", returned_at=returned_at, operator=operator)
            if result.get("ok") and receipt_id:
                self._update_receipt(receipt_id, status="已归还", next_actions=[],
                                     message="已按同一笔许可核销归还")
            return result

    def record_return(self, **kwargs: Any) -> dict[str, Any]:
        """兼容入口：既可核销领用，也可登记部署实际交回。"""
        if kwargs.get("checkout_id") is not None or kwargs.get("permit_id") is not None:
            result = self.return_checkout(
                permit_id=kwargs.get("permit_id"),
                checkout_id=kwargs.get("checkout_id"),
                returned_at=kwargs.get("returned_at") or kwargs.get("actual_end"),
                operator=kwargs.get("operator", ""),
                receipt_id=kwargs.get("receipt_id"),
            )
            if result.get("ok") or result.get("message") != "该许可尚未签出领用，不能核销归还":
                return result
            # 许可尚未签出时，允许调用方把同一请求当作部署交回处理。
        deployment_kwargs = {
            key: value for key, value in kwargs.items()
            if key in {"deployment_id", "device_code", "returned_at", "operator", "actual_end"}
        }
        if "returned_at" not in deployment_kwargs and "actual_end" in deployment_kwargs:
            deployment_kwargs["returned_at"] = deployment_kwargs.pop("actual_end")
        elif "actual_end" in deployment_kwargs:
            deployment_kwargs.pop("actual_end")
        return self.record_actual_return(**deployment_kwargs)

    def list_checkouts(self, device_code: str | None = None) -> list[dict[str, Any]]:
        rows = list(self.checkouts)
        if device_code:
            rows = [row for row in rows if row.get("device_code") == device_code]
        return [dict(row) for row in rows]

    def list_reservations(self, device_code: str | None = None) -> list[dict[str, Any]]:
        rows = list(self.reservations)
        if device_code:
            rows = [row for row in rows if row.get("device_code") == device_code]
        return [dict(row) for row in rows]


ledger = EquipmentAccessLedger()


# ---------------------------------------------------------------------------
# 模块级便捷函数（供领域服务/跨模块调用/测试直接导入）
# ---------------------------------------------------------------------------


def check_device_availability(device_code: str, start: Any, end: Any, **kwargs: Any) -> dict[str, Any]:
    return ledger.check_availability(device_code, start, end, **kwargs)


def find_available_days(device_code: str, start_date: Any, end_date: Any, **kwargs: Any) -> dict[str, Any]:
    return ledger.available_days(device_code, start_date, end_date, **kwargs)


def find_available_devices(start: Any, end: Any, **kwargs: Any) -> dict[str, Any]:
    return ledger.available_devices(start, end, **kwargs)


def register_deployment(device_code: str, start: Any, end: Any, **kwargs: Any) -> dict[str, Any]:
    return ledger.register_deployment(device_code, start, end, **kwargs)


def create_patrol_equipment_permit(device_code: str, start: Any, end: Any, **kwargs: Any) -> dict[str, Any]:
    return ledger.create_permit(device_code, start, end, **kwargs)


def submit_patrol_equipment_permit(permit_id: int, **kwargs: Any) -> dict[str, Any]:
    return ledger.submit_permit(permit_id, **kwargs)


def approve_patrol_equipment_permit(permit_id: int, **kwargs: Any) -> dict[str, Any]:
    return ledger.approve_permit(permit_id, **kwargs)


def checkout_equipment(permit_id: int, **kwargs: Any) -> dict[str, Any]:
    return ledger.checkout(permit_id, **kwargs)


def return_equipment(**kwargs: Any) -> dict[str, Any]:
    return ledger.record_return(**kwargs)


def reserve_equipment(device_code: str, start: Any, end: Any, **kwargs: Any) -> dict[str, Any]:
    return ledger.create_reservation(device_code, start, end, **kwargs)


def follow_receipt(receipt_id: str, **kwargs: Any) -> dict[str, Any]:
    return ledger.continue_from_receipt(receipt_id, **kwargs)


def swap_equipment(receipt_id: str, replacement_device_code: str, **kwargs: Any) -> dict[str, Any]:
    return ledger.accept_replacement(receipt_id, replacement_device_code, **kwargs)


# 语义化别名：查询可领日期/设备、许可、领用与归还。
query_device_available_days = find_available_days
query_available_devices = find_available_devices
check_device_available = check_device_availability
issue_permit = create_patrol_equipment_permit
submit_permit = submit_patrol_equipment_permit
approve_permit = approve_patrol_equipment_permit
checkout_permit = checkout_equipment
return_permit = return_equipment
reserve_equipment_slot = reserve_equipment
continue_receipt = follow_receipt
replace_device_by_receipt = swap_equipment
