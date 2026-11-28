# -*- coding: utf-8 -*-
"""站位领用单测试：同名设备按出厂编号拆分、同窗口唯一签收、保管归属与归还释放。"""
from __future__ import annotations

import concurrent.futures

import pytest

from app.store import store


@pytest.fixture(autouse=True)
def reset_store():
    store.reset()


def _req_service():
    from app.services.station_requisition import StationRequisitionService

    return StationRequisitionService()


def _row(requisition_id: int) -> dict:
    return store.find("station_requisition", requisition_id)


def _equipment(serial: str = "013") -> dict:
    matches = [r for r in store.rows("equipment_manifest") if str(r.get("出厂编号")) == serial]
    assert matches, f"设备 {serial} 应在设备清单中"
    return matches[0]


# ============================================================
# 同名设备按出厂编号分开
# ============================================================
def test_same_name_equipment_is_split_by_serial():
    svc = _req_service()
    entry, missing = svc.create_entry(
        {"设备名称": "CTD采水器", "出厂编号": "014", "领用站位": "S05", "计划开工时间": "2026-11-28 15:00"}
    )
    assert entry is not None and not missing
    assert entry["设备记录ID"] == _equipment("014")["id"]

    rejected, missing = svc.create_entry({"设备名称": "CTD采水器", "领用站位": "S05"})
    assert rejected is None
    assert "出厂编号" in missing


def test_signoff_requires_matching_serial():
    svc = _req_service()
    entry, _ = svc.create_entry(
        {"设备名称": "CTD采水器", "出厂编号": "099", "领用站位": "S02", "计划开工时间": "2026-11-28 17:00"}
    )
    assert entry["eligible"] is False
    assert "不在设备清单" in entry["block_reason"]
    result, message = svc.run_action(entry["id"], "签收领用")
    assert result is None
    assert "不在设备清单" in message


# ============================================================
# 同窗口只能签收一份
# ============================================================
def test_prior_booking_blocks_second_station_before_signoff():
    svc = _req_service()
    # S02 的旧预约（REQ-0001）与 S05 调配申请（REQ-0002）同窗口
    result, message = svc.run_action(2, "签收领用")
    assert result is None
    assert "S02 先行预约" in message
    assert "014" in message, "冲突提示应给出可替换设备"


def test_second_station_blocked_after_first_station_signed():
    svc = _req_service()
    entry, message = svc.run_action(1, "签收领用")
    assert entry is not None, message
    assert entry["保管站"] == "S02"
    assert _equipment("013")["保管站"] == "S02"

    result, message = svc.run_action(2, "签收领用")
    assert result is None
    assert "S02 签收" in message
    assert "13:00" in message, "应给出可继续的领取时段"
    assert "014" in message, "应给出可替换的同型号设备"


def test_reassign_moves_loser_to_other_serial():
    svc = _req_service()
    svc.run_action(1, "签收领用")
    entry, message = svc.run_action(2, "改领")
    assert entry is not None, message
    assert entry["出厂编号"] == "014"
    assert entry["领用站位"] == "S05"
    signed, message = svc.run_action(2, "签收领用")
    assert signed is not None, message
    assert _equipment("014")["保管站"] == "S05"
    assert _equipment("013")["保管站"] == "S02"


def test_concurrent_signoff_only_one_wins():
    svc = _req_service()

    def attempt(entry_id: int):
        return svc.run_action(entry_id, "签收领用")

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = [f.result() for f in [pool.submit(attempt, 1), pool.submit(attempt, 2)]]

    successes = [entry for entry, _ in results if entry is not None]
    assert len(successes) == 1, f"同一窗口只能有一份签收成功：{results}"
    assert successes[0]["领用站位"] == "S02", "先登记的预约优先"
    holders = [r for r in store.rows("station_requisition") if r.get("status") in ("已签收", "已开工")]
    assert len(holders) == 1


# ============================================================
# 开工回执
# ============================================================
def test_start_receipt_names_winner_and_loser_deadline():
    svc = _req_service()
    svc.run_action(1, "签收领用")
    svc.run_action(2, "改领")
    entry, message = svc.run_action(1, "开工核对")
    assert entry is not None, message
    receipt = entry["开工回执"]
    assert "S02" in receipt and "013" in receipt
    assert "S05" in receipt
    assert "014" in receipt


# ============================================================
# 回执丢失 / 确认断线不按超时改发
# ============================================================
def test_receipt_loss_keeps_actual_custodian():
    svc = _req_service()
    svc.run_action(1, "签收领用")
    entry, message = svc.run_action(1, "挂失回执")
    assert entry is not None, message
    assert entry["回执状态"] == "已挂失"

    # 重新取领用单仍显示实际保管站
    refetched = _row(1)
    assert refetched["保管站"] == "S02"
    assert refetched["回执状态"] == "已挂失"

    # 即便单状态被回退成待签收（模拟确认断线），设备清单仍认定 S02 保管
    refetched["status"] = "待签收"
    refetched["保管站"] = ""
    result, message = svc.run_action(2, "签收领用")
    assert result is None, "实物未归还不得改发另一站"
    assert "S02" in message

    checked, message = svc.run_action(1, "复查保管")
    assert checked is not None, message
    assert "S02" in message


def test_reissue_receipt_keeps_station():
    svc = _req_service()
    svc.run_action(1, "签收领用")
    svc.run_action(1, "挂失回执")
    entry, message = svc.run_action(1, "补发回执")
    assert entry is not None, message
    assert entry["回执状态"] == "已补发"
    assert entry["保管站"] == "S02"


# ============================================================
# 归还 / 取消释放下一班
# ============================================================
def test_return_releases_next_shift():
    svc = _req_service()
    svc.run_action(1, "签收领用")
    assert svc.run_action(2, "签收领用")[0] is None

    returned, message = svc.run_action(1, "归还设备")
    assert returned is not None, message
    equipment = _equipment("013")
    assert equipment["保管站"] in ("", None)
    assert "领用单号" not in equipment

    signed, message = svc.run_action(2, "签收领用")
    assert signed is not None, message
    assert signed["保管站"] == "S05"


def test_cancel_releases_reservation():
    svc = _req_service()
    cancelled, message = svc.run_action(1, "取消领用")
    assert cancelled is not None, message
    assert cancelled["status"] == "已取消"
    signed, message = svc.run_action(2, "签收领用")
    assert signed is not None, message
    assert signed["保管站"] == "S05"


def test_equipment_manifest_return_releases_requisition():
    from app.services.equipment_manifest import EquipmentManifestService

    svc = _req_service()
    svc.run_action(1, "签收领用")
    equipment_svc = EquipmentManifestService()
    entry, message = equipment_svc.run_action(_equipment("013")["id"], "归还设备")
    assert entry is not None, message

    assert _row(1)["status"] == "已归还"
    assert _row(1)["保管站"] == ""
    signed, message = svc.run_action(2, "签收领用")
    assert signed is not None, message


def test_signed_requisition_cannot_be_cancelled():
    svc = _req_service()
    svc.run_action(1, "签收领用")
    result, message = svc.run_action(1, "取消领用")
    assert result is None
    assert "先归还" in message


# ============================================================
# 待校验 / 已停用不能取得开工资格
# ============================================================
def test_pending_calibration_cannot_get_work_eligibility():
    svc = _req_service()
    entry, _ = svc.create_entry(
        {"设备名称": "CTD采水器", "出厂编号": "015", "领用站位": "S02", "计划开工时间": "2026-11-28 10:00"}
    )
    assert entry["eligible"] is False
    assert "待校验" in entry["block_reason"]
    result, message = svc.run_action(entry["id"], "签收领用")
    assert result is None
    assert "待校验" in message


def test_disabled_equipment_cannot_be_signed_out():
    svc = _req_service()
    equipment = _equipment("013")
    equipment["disable_reason"] = "仪器校准不合格"
    equipment["calib_failed"] = True

    result, message = svc.run_action(1, "签收领用")
    assert result is None
    assert "停用" in message
    assert _row(1)["status"] == "待签收"


# ============================================================
# 站位布设凭领用单开工
# ============================================================
def test_station_start_requires_signed_requisition():
    from app.services.station_deploy import StationDeployService

    for row in store.rows("cruise_plan"):
        row["status"] = "已批准"

    station_svc = StationDeployService()
    station_svc.run_action(4, "确认站位")
    result, message = station_svc.run_action(4, "开始作业")
    assert result is None
    assert "领用" in message

    _req_service().run_action(1, "签收领用")
    result, message = station_svc.run_action(4, "开始作业")
    assert result is not None, message
    assert _row(1)["status"] == "已开工"


def test_station_confirmation_notes_reservation():
    from app.services.station_deploy import StationDeployService

    for row in store.rows("cruise_plan"):
        row["status"] = "已批准"

    entry, message = StationDeployService().run_action(4, "确认站位")
    assert entry is not None, message
    assert "REQ-0001" in entry["equipment_confirmation"]
    assert "开工前须完成签收" in entry["equipment_confirmation"]
