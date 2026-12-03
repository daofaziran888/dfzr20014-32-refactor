"""运单异常落标的统一写入职责。

异常事件（incident）确认与客户退货（return_goods）处理在动作事务内先登记一条
「来源动作 → 运单标记」交接记录，再由本模块在同一可恢复边界内把运单置为异常。

设计要点：
- 交接记录与来源动作在同一事务落库，因此运营按动作编号一定能查到动作是否已提交，
  且交接记录不会早于、也不会随动作失败而产生。
- 真正的运单标记只在运单所在事务提交后才记为已落标（applied），查询结果不提前
  承诺尚未落库的运单结果。
- 同一 (source_module, source_id) 只有一条交接记录：重复登记、重投、重试都幂等，
  任一确认动作在标记失败后重试仍能得到应有标记。
- 标记运单时在同一事务内重新读取运单整体记录后只翻转 abnormal，定位更新写入的
  预计到达、签收状态等并行字段不会丢失。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.store import store

MODULE = "abnormal_marking"
WAYBILL_MODULE = "waybill"

PENDING = "待落标"
APPLIED = "已落标"

# 来源模块与该模块中指向运单的字段、触发落标的确认动作。
SOURCES: dict[str, dict[str, str]] = {
    "incident": {
        "entity": "异常事件",
        "waybill_field": "关联运单",
        "confirm_action": "提交事件",
    },
    "return_goods": {
        "entity": "退货记录",
        "waybill_field": "原运单号",
        "confirm_action": "处理退货",
    },
}


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _find_record(source_module: str, source_id: int) -> dict[str, Any] | None:
    return next(
        (
            r
            for r in store.rows(MODULE)
            if r.get("source_module") == source_module
            and int(r.get("source_id")) == int(source_id)
        ),
        None,
    )


class AbnormalMarker:
    """收拢事件与退货两处运单异常标记写入，并保留可追查的来源交接。"""

    # ── 阶段一：来源动作事务内登记交接（与动作同事务、同生共死） ──

    def register_handoff(self, source_module: str, source_id: int,
                         waybill_id: str, action: str) -> dict[str, Any]:
        """在来源动作事务内登记待落标交接；重复登记幂等返回既有记录。"""
        if source_module not in SOURCES:
            raise LookupError(f"未知异常来源模块：{source_module}")
        existing = _find_record(source_module, source_id)
        if existing is not None:
            return existing
        rows = store.rows(MODULE)
        record = {
            "id": max((int(r.get("id", 0)) for r in rows), default=0) + 1,
            "source_module": source_module,
            "source_id": int(source_id),
            "action": action,
            "waybill_id": str(waybill_id),
            "state": PENDING,
            "applied_at": None,
            "created_at": _now(),
            "updated_at": _now(),
        }
        rows.append(record)
        return record

    # ── 阶段二：可恢复的运单标记写入边界 ──

    def apply_source(self, source_module: str, source_id: int) -> dict[str, Any]:
        """把某个已确认来源动作对应的运单标记为异常并落定交接状态。

        - 交接缺失但来源动作确已确认时补登交接（恢复「已记录动作但看不到标记」）；
        - 已落标的交接直接返回，重试与重复投递幂等；
        - 运单缺失时保持待落标，等待运单就位后再次恢复，既有「静默不报错」行为不变；
        - 运单标记与交接置为已落标在同一事务提交，查询不会提前承诺未落库结果。
        """
        spec = SOURCES.get(source_module)
        if spec is None:
            raise LookupError(f"未知异常来源模块：{source_module}")

        with store.edit(MODULE):
            record = _find_record(source_module, source_id)
            if record is None:
                entry = store.find(source_module, source_id)
                if entry is None or entry.get("status") != "已确认":
                    raise LookupError(
                        f"{spec['entity']} {source_id} 不存在或尚未确认，无法落标"
                    )
                record = self.register_handoff(
                    source_module,
                    source_id,
                    str(entry.get(spec["waybill_field"], "")),
                    spec["confirm_action"],
                )
            if record["state"] == APPLIED:
                return record

            waybill_id = str(record.get("waybill_id", ""))
            marked = self._mark_waybill(waybill_id)
            if marked:
                record["state"] = APPLIED
                record["applied_at"] = _now()
                record["updated_at"] = _now()
            return record

    @staticmethod
    def _mark_waybill(waybill_id: str) -> bool:
        """在当前事务内重新读取整张运单后只翻转 abnormal，返回是否命中运单。"""
        wb_rows = store.rows(WAYBILL_MODULE)
        for wb in wb_rows:
            if str(wb.get("id", "")) == waybill_id:
                wb["abnormal"] = True
                return True
        return False

    def recover_pending(self) -> list[dict[str, Any]]:
        """重投所有待落标交接（恢复/补漏），逐条幂等，返回处理后的交接记录。"""
        pending = [
            (r["source_module"], int(r["source_id"]))
            for r in store.rows(MODULE)
            if r.get("state") != APPLIED
        ]
        return [self.apply_source(module, source_id) for module, source_id in pending]

    # ── 运营核对：按原异常动作回执追查来源与运单标记是否已落库 ──

    def source_result(self, source_module: str, source_id: int) -> dict[str, Any] | None:
        """按来源动作编号返回交接与运单侧的真实落库结果；无交接记录返回 None。"""
        if source_module not in SOURCES:
            raise LookupError(f"未知异常来源模块：{source_module}")
        record = _find_record(source_module, source_id)
        if record is None:
            return None
        waybill_id = str(record.get("waybill_id", ""))
        waybill = next(
            (wb for wb in store.rows(WAYBILL_MODULE) if str(wb.get("id", "")) == waybill_id),
            None,
        )
        applied = record.get("state") == APPLIED
        return {
            "source_module": source_module,
            "source_id": int(source_id),
            "action": record.get("action"),
            "waybill_id": waybill_id,
            "state": record.get("state"),
            "applied": applied,
            "applied_at": record.get("applied_at"),
            "created_at": record.get("created_at"),
            "waybill_found": waybill is not None,
            # 只反映运单端真实结果，不依据交接状态提前承诺
            "waybill_abnormal": bool(waybill is not None and waybill.get("abnormal")),
        }

    def list_records(self) -> list[dict[str, Any]]:
        """返回全部交接记录（按登记顺序），供运营看板与排障使用。"""
        return sorted(store.rows(MODULE), key=lambda r: int(r.get("id", 0)))


marker = AbnormalMarker()
