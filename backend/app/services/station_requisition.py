"""站位领用单领域服务：按「设备名称 + 出厂编号」核对设备领用归属。

关键约束：
- 同名设备按出厂编号拆成独立实物，领用单必须同时带名称和编号；
- 待签收预约有先后次序，同一窗口只能确认一份实物领取；
- 签收先落库再回执，确认断线后重新取单仍显示实际保管站，不按超时改发；
- 开工回执列出按时领到设备的站位，以及其他站位的改领截止时间和替代方案；
- 归还、取消由领用单或设备清单发起，释放下一班的领用资格；
- 待校验、已停用设备可以登记申请，但不能取得开工资格。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

ACTIVE_STATUSES = ("待签收", "已签收", "已开工")
HELD_STATUSES = ("已签收", "已开工")
CLOSED_STATUSES = ("已归还", "已取消")
SIGN_ACTIONS = ("签收领用", "确认领用", "确认领取")
ACTIVE_STATUSES = ("待签收", "已签收", "已开工")
AVAILABLE_EQUIPMENT = ("已校验", "已启用", "已归还")
SPECIAL_ACTIONS = ("改领", "改派", "调配", "复查保管", "核对保管", "挂失回执", "回执丢失", "补发回执")
DEFAULT_WINDOW_HOURS = 4


def _text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _parse_time(value: Any) -> datetime | None:
    text = _text(value)
    if not text:
        return None
    text = text.replace("~", " ").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _fmt_time(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M")


class StationRequisitionService(BaseModuleService):
    MODULE = "station_requisition"
    ENTITY = "站位领用单"
    OPERATION_TERM = "签收领用"
    LIST_FIELDS = [
        "领用单号", "设备名称", "出厂编号", "领用站位", "领用类型",
        "计划开工时间", "计划归还时间", "领用时段", "保管站", "备注说明",
    ]
    REQUIRED_FIELDS = ["设备名称", "出厂编号", "领用站位"]
    STATUS_ORDER = ["待签收", "已签收", "已开工", "已归还", "已取消"]
    ACTION_RULES = {
        "提交申请": "待签收",
        "签收领用": "已签收",
        "开工核对": "已开工",
        "归还设备": "已归还",
        "取消领用": "已取消",
    }
    NEGATIVE_ACTIONS = ["取消领用"]

    # ------------------------------------------------------------
    # 领用单生命周期
    # ------------------------------------------------------------
    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [field for field in self.REQUIRED_FIELDS if not _text(values.get(field))]
        if missing:
            return None, missing

        window_start = _parse_time(values.get("计划开工时间") or values.get("领用时段"))
        window_end = window_start + timedelta(hours=DEFAULT_WINDOW_HOURS) if window_start else None

        rows = store.rows(self.MODULE)
        entry: dict[str, Any] = {
            "id": max((int(row.get("id", 0)) for row in rows), default=0) + 1,
            "status": "待签收",
            "pending": True,
            "abnormal": False,
            "领用单号": _text(values.get("领用单号")) or f"REQ-{entry_seq(rows):04d}",
            "设备名称": _text(values.get("设备名称")),
            "出厂编号": _text(values.get("出厂编号")),
            "领用站位": _text(values.get("领用站位")),
            "领用类型": _text(values.get("领用类型")) or "预约领用",
            "计划开工时间": _fmt_time(window_start) if window_start else "",
            "计划归还时间": _text(values.get("计划归还时间")),
            "领用时段": _text(values.get("领用时段"))
            or (f"{_fmt_time(window_start)}~{window_end.strftime('%H:%M')}" if window_start and window_end else ""),
            "保管站": "",
            "签收人": "",
            "签收时间": "",
            "备注说明": _text(values.get("备注说明")),
        }

        place = _text(values.get("领用站位"))
        target = self._station(place)
        if target is not None:
            entry["站位记录ID"] = target.get("id")
        equipment, problem = self._equipment(entry["设备名称"], entry["出厂编号"])
        if equipment is not None:
            entry["设备记录ID"] = equipment.get("id")
            entry["设备状态"] = equipment.get("status", "")
        if problem:
            # 只登记申请，不进入可签收队列
            entry["status"] = "待签收"
            entry["eligible"] = False
            entry["block_reason"] = problem
            entry["pending"] = False
            entry["abnormal"] = True
        else:
            entry["eligible"] = True
            self._refresh_eligibility(entry)

        rows.append(entry)
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        action = _text(action)
        if action in SPECIAL_ACTIONS:
            return self.special_action(entry_id, action)

        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        key = self._equipment_key(entry)
        with store.lock(f"equipment:{key}"):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            guard, target, message = self._guard(action, entry)
            if guard:
                return None, message
            before = dict(entry)
            entry["status"] = target
            entry["pending"] = target in ("待签收", "已签收", "已开工")
            entry["abnormal"] = action in self.NEGATIVE_ACTIONS
            entry["last_action"] = action
            entry["last_action_time"] = _now()
            message = self._apply_effects(action, entry)
            if message:
                entry.clear()
                entry.update(before)
                return None, message
        return entry, f"{self.ENTITY}已{action}"

    def special_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action in ("改领", "改派", "调配"):
            return self.reassign(entry_id)
        if action in ("复查保管", "核对保管"):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            holder = self._holder_of(entry)
            if holder is None:
                return None, "该设备的领用归属尚未落库，请重新签收后再核对"
            entry["复查时间"] = _now()
            entry["复查结果"] = f"{holder.get('领用站位')} 保管（领用单 {holder.get('领用单号')}）"
            return entry, f"设备仍由 {holder.get('领用站位')} 保管，领用单 {holder.get('领用单号')} 未归还"

        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action in ("挂失回执", "回执丢失"):
            entry["回执状态"] = "已挂失"
            entry["回执丢失"] = True
            entry["pending"] = True
            store.mark_idempotent(f"{self.MODULE}:{entry_id}:{action}")
            return entry, "已登记回执丢失；保管归属以设备清单和领用单为准，不因回执丢失改发他站"
        if action == "补发回执":
            if entry.get("status") not in HELD_STATUSES:
                return None, "只有已签收或已开工的领用单可以补发回执"
            entry["回执状态"] = "已补发"
            entry["回执丢失"] = False
            entry["补发时间"] = _now()
            return entry, f"已补发回执，设备仍由 {entry.get('保管站') or entry.get('领用站位')} 保管"
        return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

    def _guard(self, action: str, entry: dict[str, Any]) -> tuple[bool, str, str]:
        """返回 (是否拦截, 目标状态, 提示)。"""
        status = entry.get("status")
        if action in ("提交申请", "签收领用", "确认领用", "确认领取"):
            if action == "提交申请" and status == "已取消":
                return True, "", "已取消的领用单需重新登记，不能直接恢复"
            if action in SIGN_ACTIONS:
                if status == "已签收":
                    holder = entry.get("保管站") or entry.get("领用站位")
                    return True, "", (
                        f"该领用单已签收，设备仍由 {holder} 保管"
                        f"（领用单 {entry.get('领用单号')}），请勿重复领取"
                    )
                if status == "已开工":
                    return True, "", "该领用单已开工核对，请勿重复领取"
                if status in CLOSED_STATUSES:
                    return True, "", f"领用单{status}，不能再签收"
            if action == "提交申请" and status in HELD_STATUSES:
                return True, "", "已签收的领用单不能再提交申请"
            prepared = self._prepare(entry, sign=action in SIGN_ACTIONS)
            if prepared:
                return True, "", prepared
            return False, "待签收" if action == "提交申请" else "已签收", ""

        if action == "开工核对":
            if status != "已签收":
                return True, "", "只有已签收的领用单可以开工核对"
            return False, "已开工", ""

        if action == "归还设备":
            if status not in HELD_STATUSES:
                return True, "", "只有已签收或已开工的领用单可以归还"
            return False, "已归还", ""

        if action == "取消领用":
            if status in CLOSED_STATUSES:
                return True, "", f"领用单{status}，无需重复取消"
            if status in HELD_STATUSES:
                return True, "", "设备已签出，须先归还再取消"
            return False, "已取消", ""

        if action not in self.ACTION_RULES:
            return True, "", f"动作「{action}」不属于{self.MODULE}可执行范围"
        return True, "", f"动作「{action}」不属于{self.MODULE}可执行范围"

    def _prepare(self, entry: dict[str, Any], *, sign: bool) -> str | None:
        """校验设备与站位资格；签收时还要处理同窗口占用。返回错误文本或 None。"""
        entry.pop("block_reason", None)
        entry.pop("conflict_with", None)
        entry.pop("next_available", None)
        entry.pop("alternative", None)

        target = self._station(_text(entry.get("领用站位")))
        if target is not None and target.get("status") == "已跳过":
            return f"站位「{target.get('站位编号')}」已跳过，不能领用设备"

        equipment, problem = self._equipment(_text(entry.get("设备名称")), _text(entry.get("出厂编号")))
        if equipment is None:
            return problem or "设备不在设备清单中，不能取得开工资格"
        if problem:
            entry["设备状态"] = equipment.get("status", "")
            return problem
        entry["设备记录ID"] = equipment.get("id")
        entry["设备状态"] = equipment.get("status", "")

        if sign:
            holder = self._holder_of(entry)
            if holder is not None and int(holder.get("id", 0)) != int(entry.get("id", 0)):
                entry["conflict_with"] = holder.get("领用单号")
                entry["next_available"] = holder.get("计划归还时间") or holder.get("领用时段") or "待归还"
                alternative = self._alternative_text(entry)
                entry["alternative"] = alternative
                return (
                    f"设备「{entry.get('设备名称')} {entry.get('出厂编号')}」已由 "
                    f"{holder.get('领用站位')} 签收（领用单 {holder.get('领用单号')}），"
                    f"同一窗口只能确认一份领取；可继续的领取时段：{entry['next_available']}，"
                    f"{alternative}"
                )
            prior = self._prior_booking(entry)
            if prior is not None:
                entry["conflict_with"] = prior.get("领用单号")
                entry["next_available"] = (
                    prior.get("计划归还时间")
                    or _text(prior.get("领用时段")).split("~")[-1]
                    or "前序预约退回或归还后"
                )
                entry["alternative"] = self._alternative_text(entry)
                return (
                    f"设备「{entry.get('设备名称')} {entry.get('出厂编号')}」的本次窗口已由 "
                    f"{prior.get('领用站位')} 先行预约（领用单 {prior.get('领用单号')}），"
                    f"须待 {entry['next_available']} 后方可领取；{entry['alternative']}"
                )

        delivery = self._window(entry, equipment)
        if delivery is not None:
            entry["领用时段"] = delivery
        entry["eligible"] = True
        return None

    def _apply_effects(self, action: str, entry: dict[str, Any]) -> str | None:
        """状态提交成功后的跨模块落库。返回错误文本表示需要回滚。"""
        equipment = store.find("equipment_manifest", int(entry.get("设备记录ID", 0) or 0))
        if equipment is None:
            equipment = self._equipment(_text(entry.get("设备名称")), _text(entry.get("出厂编号")))[0]
        station = _text(entry.get("领用站位"))

        if action in SIGN_ACTIONS:
            if equipment is None:
                return "设备不在设备清单中，无法签收"
            blocked = self._equipment_block_reason(equipment)
            if blocked:
                return blocked
            if _text(equipment.get("领用单号")) and _text(equipment.get("领用单号")) != _text(entry.get("领用单号")):
                return f"设备当前仍由领用单 {equipment.get('领用单号')} 保管，不能重复签出"
            entry["签收时间"] = _now()
            entry["签收人"] = entry.get("签收人") or f"{station} 领用人"
            entry["保管站"] = station
            entry["保管人"] = _text(equipment.get("保管人"))
            entry["回执状态"] = "已签收"
            entry["回执"] = f"{entry.get('领用单号')} | {entry.get('设备名称')} {entry.get('出厂编号')} | {station}"
            equipment["status"] = "已启用"
            equipment["当前状态"] = "已借出"
            equipment["所在位置"] = station
            equipment["保管站"] = station
            equipment["保管人"] = entry["签收人"]
            equipment["领用单号"] = entry.get("领用单号")
            equipment["借出时间"] = entry["签收时间"]
            equipment["pending"] = True
            return None

        if action == "开工核对":
            entry["开工时间"] = _now()
            entry["开工资格"] = True
            entry["开工回执"] = self._start_receipt(entry)
            other = self._other_pending(entry)
            if other is not None:
                other["next_available"] = entry.get("计划归还时间") or "本班到站后"
                other["alternative"] = self._alternative_text(other)
            return None

        if action == "归还设备":
            entry["归还时间"] = _now()
            entry["保管站"] = ""
            if (
                equipment is not None
                and _text(equipment.get("领用单号")) == _text(entry.get("领用单号"))
            ):
                self._release_equipment(equipment, entry)
            entry["备注说明"] = f"{entry.get('备注说明', '')} | 已归还，释放下一班领用资格".strip(" |")
            return None

        if action == "取消领用":
            if equipment is not None and equipment.get("领用单号") == entry.get("领用单号"):
                self._release_equipment(equipment, entry)
            entry["取消时间"] = _now()
            return None
        return None

    # ------------------------------------------------------------
    # 保管归属与回执
    # ------------------------------------------------------------
    def _holder_of(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        """同一设备当前实际保管归谁。

        设备清单上落库的领用单号/保管站是权威来源：即便签收回执丢失、
        领用单确认断线甚至单状态被回退，只要实物未归还，就仍按保管站认定，
        不能仅凭超时把设备发给另一站。其次才扫描处于已签收/已开工的单。
        """
        key = self._equipment_key(entry)
        equipment, _ = self._equipment(_text(entry.get("设备名称")), _text(entry.get("出厂编号")))
        if equipment is not None:
            holder_no = _text(equipment.get("领用单号"))
            holder_station = _text(equipment.get("保管站"))
            if holder_no or holder_station:
                for row in store.rows(self.MODULE):
                    if self._equipment_key(row) != key:
                        continue
                    by_no = holder_no and _text(row.get("领用单号")) == holder_no
                    by_station = holder_station and _text(row.get("保管站")) == holder_station
                    if by_no or (by_station and row.get("status") in HELD_STATUSES):
                        return row
                if holder_no or holder_station:
                    return {
                        "领用单号": holder_no or "（回执待补）",
                        "领用站位": holder_station or _text(equipment.get("所在位置")),
                        "保管站": holder_station,
                        "status": "已签收",
                        "计划归还时间": "",
                        "_from_equipment": True,
                    }
        for row in store.rows(self.MODULE):
            if row.get("status") in HELD_STATUSES and self._equipment_key(row) == key:
                return row
        return None

    def _prior_booking(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        """同一设备、同一窗口、更早登记的待签收单。"""
        start = _parse_time(entry.get("计划开工时间"))
        end = _parse_time(entry.get("领用时段", "").split("~")[-1]) if "~" in _text(entry.get("领用时段")) else None
        mine = int(entry.get("id", 0))
        for row in store.rows(self.MODULE):
            if int(row.get("id", 0)) >= mine or row.get("status") != "待签收":
                continue
            if self._equipment_key(row) != self._equipment_key(entry):
                continue
            if not row.get("eligible", True):
                continue
            if start is None:
                if _text(row.get("计划开工时间")) == _text(entry.get("计划开工时间")):
                    return row
                continue
            other_start = _parse_time(row.get("计划开工时间"))
            if other_start is None:
                continue
            other_end = _parse_time(row.get("领用时段", "").split("~")[-1]) if "~" in _text(row.get("领用时段")) else None
            if other_end is None:
                other_end = other_start + timedelta(hours=DEFAULT_WINDOW_HOURS)
            window_end = end or start + timedelta(hours=DEFAULT_WINDOW_HOURS)
            if other_start < window_end and start < other_end:
                return row
        return None

    def _start_receipt(self, entry: dict[str, Any]) -> str:
        pieces = [
            f"{entry.get('领用站位')} 已按时领到 {entry.get('设备名称')} {entry.get('出厂编号')}",
            f"领用单 {entry.get('领用单号')}，签收 {entry.get('签收时间')}",
            f"开工资格有效，计划归还 {entry.get('计划归还时间') or '未约定'}",
        ]
        mine = int(entry.get("id", 0))
        for other in store.rows(self.MODULE):
            if int(other.get("id", 0)) == mine:
                continue
            if _text(other.get("设备名称")) != _text(entry.get("设备名称")):
                continue
            if other.get("status") in CLOSED_STATUSES:
                continue
            station = other.get("领用站位")
            if other.get("status") in HELD_STATUSES and _text(other.get("保管站")) == _text(entry.get("保管站")):
                continue
            if _text(other.get("出厂编号")) != _text(entry.get("出厂编号")):
                pieces.append(
                    f"{station} 调配申请已改领 {other.get('设备名称')} {other.get('出厂编号')}"
                    f"（领用单 {other.get('领用单号')}，{other.get('改领说明') or '待签收'}）"
                )
                continue
            deadline = other.get("next_available") or other.get("计划开工时间") or "本窗口结束前"
            pieces.append(
                f"{station} 须在 {deadline} 前改领"
                f"（{other.get('alternative') or self._alternative_text(other)}）"
            )
        return "；".join(pieces)

    def _other_pending(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        mine = int(entry.get("id", 0))
        for row in store.rows(self.MODULE):
            if int(row.get("id", 0)) == mine or row.get("status") not in ("待签收", "已签收"):
                continue
            if self._equipment_key(row) != self._equipment_key(entry):
                continue
            if not row.get("eligible", True):
                continue
            return row
        return None

    def _alternative_text(self, entry: dict[str, Any]) -> str:
        candidates = []
        for row in store.rows("equipment_manifest"):
            if row.get("status") not in AVAILABLE_EQUIPMENT:
                continue
            if self._equipment_block_reason(row):
                continue
            if _text(row.get("设备名称")) != _text(entry.get("设备名称")):
                continue
            if _text(row.get("出厂编号")) == _text(entry.get("出厂编号")):
                continue
            if self._holder_of({**entry, "出厂编号": row.get("出厂编号")}) is not None:
                continue
            candidates.append(_text(row.get("出厂编号")))
        if candidates:
            return "可替换同型号设备：" + "、".join(candidates)
        return "同型号暂无其他可借设备，须等待归还后再领"

    def _release_equipment(self, equipment: dict[str, Any], entry: dict[str, Any]) -> None:
        equipment["status"] = "已归还"
        equipment["当前状态"] = "已归还"
        equipment["所在位置"] = "设备库"
        equipment["保管站"] = ""
        equipment.pop("领用单号", None)
        equipment["pending"] = False
        equipment["last_returned_by"] = entry.get("领用单号")
        equipment["last_returned_at"] = _now()

    # ------------------------------------------------------------
    # 冲突与改领
    # ------------------------------------------------------------
    def reassign(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        """给同一设备的落选领用单改领可用设备或顺延窗口。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if entry.get("status") in CLOSED_STATUSES:
            return None, f"领用单{entry.get('status')}，不能改领"

        key = self._equipment_key(entry)
        with store.lock(f"equipment:{key}"):
            holder = self._holder_of(entry)
            if holder is not None and int(holder.get("id", 0)) != entry_id:
                successor = self._next_available_equipment(entry)
                if successor is not None:
                    self._move_to(entry, successor, "原设备由 {station} 保管，改领同型号 {serial}".format(
                        station=holder.get("领用站位"), serial=successor.get("出厂编号")
                    ))
                else:
                    self._defer(entry, holder, "原设备由 {station} 保管".format(
                        station=holder.get("领用站位")
                    ))
                return entry, entry["改领说明"]

            prior = self._prior_booking(entry)
            if prior is not None:
                successor = self._next_available_equipment(entry)
                if successor is not None:
                    self._move_to(entry, successor, f"窗口冲突，改领同型号 {successor.get('出厂编号')}")
                else:
                    self._defer(entry, prior, "窗口冲突")
                return entry, entry["改领说明"]

            return None, "该设备当前没有同窗口冲突，无需改领"

    def _move_to(self, entry: dict[str, Any], equipment: dict[str, Any], reason: str) -> None:
        """改领到同型号的另一台实物：连同设备记录与时段一起换掉。"""
        entry["改领原设备"] = f"{entry.get('设备名称')} {entry.get('出厂编号')}"
        entry["设备名称"] = equipment.get("设备名称") or entry.get("设备名称")
        entry["出厂编号"] = equipment.get("出厂编号")
        entry["设备记录ID"] = equipment.get("id")
        entry["设备状态"] = equipment.get("status", "")
        entry["改领说明"] = reason
        entry["改领时间"] = _now()
        entry["pending"] = True

    def _defer(self, entry: dict[str, Any], occupied_by: dict[str, Any], reason: str) -> None:
        """同型号没有富余实物时只能顺延窗口，不能把别站的设备改给本单。"""
        deadline = (
            occupied_by.get("计划归还时间")
            or _text(occupied_by.get("领用时段")).split("~")[-1]
            or "设备归还后"
        )
        entry["next_available"] = deadline
        entry["改领说明"] = f"{reason}，同型号暂无可借设备，窗口顺延至 {deadline}"
        entry["改领时间"] = _now()
        entry["pending"] = True

    def _next_available_equipment(self, entry: dict[str, Any]) -> dict[str, Any] | None:
        for row in store.rows("equipment_manifest"):
            if row.get("status") not in AVAILABLE_EQUIPMENT:
                continue
            if self._equipment_block_reason(row):
                continue
            if _text(row.get("设备名称")) != _text(entry.get("设备名称")):
                continue
            if _text(row.get("出厂编号")) == _text(entry.get("出厂编号")):
                continue
            probe = {**entry, "出厂编号": row.get("出厂编号")}
            if self._holder_of(probe) is None and self._prior_booking(probe) is None:
                return row
        return None

    # ------------------------------------------------------------
    # 跨模块入口（设备清单 / 站位布设调用）
    # ------------------------------------------------------------
    def release_for_equipment(self, equipment: dict[str, Any], reason: str) -> list[str]:
        """设备清单归还或停用后，释放该设备上的领用单并记录原因。"""
        released: list[str] = []
        key = self._equipment_key(equipment)
        equipment_no = _text(equipment.get("领用单号"))
        for row in store.rows(self.MODULE):
            if self._equipment_key(row) != key:
                continue
            if row.get("status") not in ACTIVE_STATUSES:
                continue
            if equipment_no:
                # 只释放当前实际签出的那一单，别站的预约不受影响
                if _text(row.get("领用单号")) != equipment_no:
                    continue
            elif row.get("status") not in HELD_STATUSES:
                # 设备从未签出，退库/停用不应抹掉待签收的预约
                continue
            row["status"] = "已归还"
            row["pending"] = False
            row["保管站"] = ""
            row["归还时间"] = _now()
            row["备注说明"] = f"{row.get('备注说明', '')} | {reason}".strip(" |")
            released.append(_text(row.get("领用单号")))
        return released

    def start_gate(self, station: dict[str, Any]) -> str | None:
        """站位开工前确认本次作业有已签收的领用单。返回错误文本或 None。"""
        entry = self._held_for_station(station)
        if entry is None:
            return f"站位「{station.get('站位编号')}」本次作业尚未领用设备，不能开始作业"
        if entry.get("status") != "已开工":
            entry["status"] = "已开工"
            entry["pending"] = True
            entry["开工资格"] = True
            entry["开工时间"] = _now()
            entry["开工回执"] = self._start_receipt(entry)
        return None

    def confirm_for_station(self, station: dict[str, Any]) -> str | None:
        """确认站位时核对所属领用单，返回附加到站位记录上的提示。

        已签收的优先；仅有预约时也标注出来，提醒值班领队在开工前完成签收。
        """
        entry = self._held_for_station(station)
        if entry is not None:
            return (
                f"由领用单 {entry.get('领用单号')} 确认设备 "
                f"{entry.get('设备名称')} {entry.get('出厂编号')}"
            )
        identifiers = self._station_identifiers(station)
        for row in store.rows(self.MODULE):
            if row.get("status") == "待签收" and _text(row.get("领用站位")) in identifiers:
                return (
                    f"已预约领用单 {row.get('领用单号')} 设备 "
                    f"{row.get('设备名称')} {row.get('出厂编号')}，开工前须完成签收"
                )
        return None

    @staticmethod
    def _station_identifiers(station: dict[str, Any]) -> set[str]:
        return {
            _text(station.get("站位编号")),
            _text(station.get("id")),
        } - {""}

    def _held_for_station(self, station: dict[str, Any]) -> dict[str, Any] | None:
        identifiers = self._station_identifiers(station)
        for row in store.rows(self.MODULE):
            if row.get("status") in HELD_STATUSES and _text(row.get("领用站位")) in identifiers:
                return row
        return None

    # ------------------------------------------------------------
    # 查询辅助
    # ------------------------------------------------------------
    def _equipment(self, name: str, serial: str) -> tuple[dict[str, Any] | None, str | None]:
        if not _text(serial):
            return None, "缺少出厂编号：同名设备必须按出厂编号领用"
        matches = [
            row for row in store.rows("equipment_manifest")
            if _text(row.get("设备名称")) == _text(name) and _text(row.get("出厂编号")) == _text(serial)
        ]
        if not matches:
            return None, f"设备「{_text(name)} {_text(serial)}」不在设备清单中"
        equipment = matches[0]
        blocked = self._equipment_block_reason(equipment)
        if blocked:
            return equipment, f"设备「{_text(name)} {_text(serial)}」{blocked}，不能取得开工资格"
        return equipment, None

    @staticmethod
    def _equipment_block_reason(equipment: dict[str, Any]) -> str | None:
        if equipment.get("calib_failed") or equipment.get("disable_reason"):
            return "已停用"
        status = _text(equipment.get("status"))
        if status in ("待校验", "已停用"):
            return status
        return None

    def _station(self, value: str) -> dict[str, Any] | None:
        if not _text(value):
            return None
        for row in store.rows("station_deploy"):
            if _text(row.get("站位编号")) == _text(value) or str(row.get("id")) == _text(value):
                return row
        return None

    def _window(self, entry: dict[str, Any], equipment: dict[str, Any]) -> str | None:
        current = _text(entry.get("领用时段"))
        if "~" in current:
            return current
        start = _parse_time(entry.get("计划开工时间")) or _parse_time(current)
        if start is None:
            return None
        end = start + timedelta(hours=DEFAULT_WINDOW_HOURS)
        return f"{_fmt_time(start)}~{end.strftime('%H:%M')}"

    def _refresh_eligibility(self, entry: dict[str, Any]) -> None:
        equipment_state = _text(entry.get("设备状态"))
        if equipment_state in ("待校验", "已停用"):
            entry["eligible"] = False
            entry["block_reason"] = entry.get("block_reason") or f"设备{equipment_state}，不能取得开工资格"
        else:
            entry["eligible"] = True
            entry.pop("block_reason", None)
            entry["abnormal"] = False

    @staticmethod
    def _equipment_key(entry: dict[str, Any]) -> str:
        return f"{_text(entry.get('设备名称'))}::{_text(entry.get('出厂编号'))}"

def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def entry_seq(rows: list[dict[str, Any]]) -> int:
    return max((int(row.get("id", 0)) for row in rows), default=0) + 1
