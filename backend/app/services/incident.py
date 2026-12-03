"""异常事件领域服务：记录运输异常事件，确认后标记关联运单为异常。

运单异常标记收拢到统一的异常落标写入职责（abnormal_marking）：
- 动作事务内先登记「事件动作 → 运单」交接，保证动作与交接同生共死；
- 事务提交后再通过可恢复边界写入运单标记，失败后重投仍能补齐。
"""
from __future__ import annotations

from typing import Any

from app.services.abnormal_marking import marker
from app.services.base import BaseModuleService
from app.store import store


class IncidentService(BaseModuleService):
    MODULE = "incident"
    ENTITY = "事件记录"
    OPERATION_TERM = "提交事件"
    ACTION_HOLD = None
    LIST_FIELDS = ["事件类型", "关联运单", "发生时间", "处理措施", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["事件类型", "关联运单", "发生时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交事件": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    VALID_TYPES = {"延误", "货损", "丢失", "拒收", "其他"}

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        event_type = str(values.get("事件类型", "")).strip()
        if event_type and event_type not in self.VALID_TYPES:
            valid_str = "、".join(sorted(self.VALID_TYPES))
            return f"事件类型必须为{valid_str}之一"
        return None

    def _handoff_in_transaction(self, entry: dict[str, Any], action: str) -> None:
        if action == "提交事件" and entry.get("status") == "已确认":
            marker.register_handoff(
                self.MODULE,
                int(entry["id"]),
                str(entry.get("关联运单", "")),
                action,
            )

    def _cross_module_side_effect(self, entry: dict[str, Any], action: str) -> None:
        if action == "提交事件" and entry.get("status") == "已确认":
            marker.apply_source(self.MODULE, int(entry["id"]))

    def count_incidents(self, waybill_id: int) -> int:
        """返回指定运单的异常事件数量。"""
        rows = store.rows(self.MODULE)
        return sum(1 for r in rows if str(r.get("关联运单")) == str(waybill_id))
