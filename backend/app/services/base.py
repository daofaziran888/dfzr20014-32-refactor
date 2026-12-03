"""模块服务基类：共享查询、登记、动作和统计骨架。跨模块副作用在事务提交后执行。"""
from __future__ import annotations

from typing import Any

from app.store import store


class BaseModuleService:
    MODULE = ""
    ENTITY = ""
    LIST_FIELDS: list[str] = []
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER: list[str] = []
    ACTION_RULES: dict[str, str] = {}
    NEGATIVE_ACTIONS: list[str] = []
    ACTION_HOLD = None

    def list_entries(self, *, filters=None, keyword=None, status=None, page=1, size=20):
        rows = list(store.rows(self.MODULE))
        for field, expected in (filters or {}).items():
            if field in self.LIST_FIELDS:
                rows = [r for r in rows if expected.casefold() in str(r.get(field, "")).casefold()]
        if keyword and self.LIST_FIELDS:
            f = self.LIST_FIELDS[0]
            rows = [r for r in rows if keyword.casefold() in str(r.get(f, "")).casefold()]
        if status:
            rows = [r for r in rows if r.get("status") == status]
        total = len(rows)
        return rows[(page - 1) * size: (page - 1) * size + size], total

    def get_entry(self, entry_id):
        return store.find(self.MODULE, entry_id)

    def create_entry(self, values):
        with store.edit(self.MODULE):
            missing = [f for f in self.REQUIRED_FIELDS if values.get(f) is None or str(values.get(f)).strip() == ""]
            if missing:
                return None, missing
            err = self._validate_business(values)
            if err:
                return None, [err]
            return self._create_entry(values)

    def _validate_business(self, values):
        return None

    def _create_entry(self, values):
        rows = store.rows(self.MODULE)
        eid = max((int(r.get("id", 0)) for r in rows), default=0) + 1
        entry = {"id": eid}
        for f in self.LIST_FIELDS:
            entry[f] = values.get(f)
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        self._on_created(entry, values)
        rows.append(entry)
        return entry, []

    def _on_created(self, entry, values):
        pass

    def run_action(self, entry_id, action):
        result = None
        msg = ""
        with store.edit(self.MODULE):
            result, msg = self._run_action(entry_id, action)
        if result is not None:
            self._cross_module_side_effect(result, action)
        return result, msg

    def _run_action(self, entry_id, action):
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        hold = self.ACTION_HOLD
        if hold and action == hold['action']:
            f = hold['match_field']
            if not entry.get(f):
                return None, f"缺少{f}，无法核验"
            if any(r.get(f) == entry[f] and r['status'] == hold['source_status'] for r in store.rows(hold['source'])):
                return None, hold['message']
        err = self._pre_action_check(entry, action)
        if err:
            return None, err
        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        # 动作尚未提交时登记的跨模块交接：与动作处于同一事务，动作回滚则交接一并回滚。
        self._handoff_in_transaction(entry, action)
        return entry, f"{self.ENTITY}已{action}"

    def _pre_action_check(self, entry, action):
        return None

    def _handoff_in_transaction(self, entry, action):
        """子类可重写：动作事务内登记跨模块交接，保证交接不早于动作落库。"""
        pass

    def _cross_module_side_effect(self, entry, action):
        """子类可重写：动作完成后的跨模块副作用（在事务提交后执行）。"""
        pass

    def domain_snapshot(self):
        rows = store.rows(self.MODULE)
        return {
            "module": self.MODULE, "entity": self.ENTITY,
            "artifact": f"{self.ENTITY}状态记录", "count": len(rows),
            "by_status": {s: sum(1 for r in rows if r.get("status") == s) for s in self.STATUS_ORDER},
            "abnormal": sum(1 for r in rows if r.get("abnormal")),
        }