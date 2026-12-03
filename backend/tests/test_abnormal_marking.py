"""异常落标统一写入职责测试。

覆盖：事件/退货共用可恢复写入边界、动作回执可核对、交错提交与崩溃恢复、
缺失运单补落、并行更新不丢失、重投幂等，以及运营查询路由的返回契约。
"""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


class AbnormalMarkingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(self.tmp.name) / "test.sqlite3")
        os.environ["WORKBENCH_DB"] = db_path
        from contextlib import closing
        import json
        from app.store import store, _txn_ctx
        from app.seed import SEED_ROWS
        _txn_ctx.set(None)
        store.path = Path(db_path)
        store.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(store.connect()) as db, db:
            db.execute("DROP TABLE IF EXISTS modules")
            db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
            )

    def tearDown(self):
        from app.store import _txn_ctx
        _txn_ctx.set(None)
        self.tmp.cleanup()

    def _create_waybill(self):
        from app.services.waybill import WaybillService
        wb, _ = WaybillService().create_entry({
            "调度单号": "D-001", "实际装车时间": "2026-12-01 09:00",
            "预计到达": "2026-12-05 18:00",
        })
        return wb

    def _confirm_incident(self, waybill_id, event_type="延误"):
        from app.services.incident import IncidentService
        svc = IncidentService()
        entry, _ = svc.create_entry({
            "事件类型": event_type, "关联运单": str(waybill_id),
            "发生时间": "2026-12-03 08:00",
        })
        result, msg = svc.run_action(entry["id"], "提交事件")
        return entry, result, msg

    def _confirm_return(self, waybill_id):
        from app.services.return_goods import ReturnGoodsService
        svc = ReturnGoodsService()
        entry, _ = svc.create_entry({
            "原运单号": str(waybill_id), "退货原因": "质量问题", "退货数量": 3,
        })
        result, msg = svc.run_action(entry["id"], "处理退货")
        return entry, result, msg

    # ── 既有行为保持：动作回执、模块状态、运单异常结果 ──

    def test_incident_keeps_original_contract(self):
        from app.store import store
        wb = self._create_waybill()
        entry, result, msg = self._confirm_incident(wb["id"])
        self.assertEqual(msg, "事件记录已提交事件")
        self.assertEqual(result["status"], "已确认")
        self.assertFalse(result["pending"])
        self.assertTrue(store.find("waybill", wb["id"]).get("abnormal"))

    def test_return_keeps_original_contract(self):
        from app.store import store
        wb = self._create_waybill()
        entry, result, msg = self._confirm_return(wb["id"])
        self.assertEqual(msg, "退货记录已处理退货")
        self.assertEqual(result["status"], "已确认")
        self.assertFalse(result["pending"])
        self.assertTrue(store.find("waybill", wb["id"]).get("abnormal"))

    def test_missing_waybill_stays_silent_and_recovers_later(self):
        from app.services.abnormal_marking import marker
        from app.store import store
        # 指向不存在的运单：动作照常确认，且不抛错（与原行为一致）
        entry, result, _ = self._confirm_incident(9999)
        self.assertEqual(result["status"], "已确认")
        record = marker.source_result("incident", entry["id"])
        self.assertIsNotNone(record)
        self.assertEqual(record["state"], "待落标")
        self.assertFalse(record["applied"])
        self.assertFalse(record["waybill_found"])
        self.assertFalse(record["waybill_abnormal"])
        # 运单后来就位，重投后补齐标记
        from app.services.waybill import WaybillService
        late_wb, _ = WaybillService().create_entry({
            "调度单号": "D-LATE", "实际装车时间": "2026-12-01 09:00",
            "预计到达": "2026-12-05 18:00",
        })
        with store.edit("waybill"):
            store.find("waybill", late_wb["id"])["id"] = 9999
        redelivered = marker.apply_source("incident", entry["id"])
        self.assertEqual(redelivered["state"], "已落标")
        self.assertTrue(store.find("waybill", 9999).get("abnormal"))

    # ── 同一张运单两项更新：延误事件 + 客户退货，各自只影响指向的运单 ──

    def test_incident_and_return_share_marker_on_same_waybill(self):
        from app.services.abnormal_marking import marker
        from app.store import store
        wb1 = self._create_waybill()
        wb2 = self._create_waybill()
        inc, inc_result, _ = self._confirm_incident(wb1["id"], "延误")
        ret, ret_result, _ = self._confirm_return(wb1["id"])

        # 只有被指向的运单1被标记，运单2不受影响
        self.assertTrue(store.find("waybill", wb1["id"]).get("abnormal"))
        self.assertFalse(store.find("waybill", wb2["id"]).get("abnormal"))

        # 两个原动作编号都能查到各自的来源与已落库结果
        inc_view = marker.source_result("incident", inc["id"])
        ret_view = marker.source_result("return_goods", ret["id"])
        self.assertEqual(inc_view["source_module"], "incident")
        self.assertEqual(inc_view["action"], "提交事件")
        self.assertEqual(inc_view["waybill_id"], str(wb1["id"]))
        self.assertTrue(inc_view["applied"] and inc_view["waybill_abnormal"])
        self.assertEqual(ret_view["source_module"], "return_goods")
        self.assertEqual(ret_view["action"], "处理退货")
        self.assertTrue(ret_view["applied"] and ret_view["waybill_abnormal"])

        records = marker.list_records()
        self.assertEqual(len(records), 2)
        self.assertEqual({r["source_module"] for r in records},
                         {"incident", "return_goods"})

    # ── 交错提交：位置更新与已签收状态在设异常时不丢失 ──

    def test_parallel_eta_and_signed_status_survive_abnormal_marking(self):
        from app.services.return_goods import ReturnGoodsService
        from app.services.tracking import TrackingService
        from app.services.receipt import ReceiptService
        from app.services.abnormal_marking import marker
        from app.store import store

        wb = self._create_waybill()

        # 司机补报位置：更新预计到达
        tr, _ = TrackingService().create_entry({
            "关联运单": str(wb["id"]), "当前坐标": "服务区A",
            "到达时间": "2026-12-03 14:00",
        })
        TrackingService().run_action(tr["id"], "上报位置")
        eta_after_tracking = store.find("waybill", wb["id"])["预计到达"]
        self.assertNotEqual(eta_after_tracking, "2026-12-05 18:00")

        # 已签收
        rc, _ = ReceiptService().create_entry({
            "运单号": str(wb["id"]), "收货人": "张三",
            "签收时间": "2026-12-04 10:00",
        })
        ReceiptService().run_action(rc["id"], "确认签收")
        self.assertEqual(store.find("waybill", wb["id"])["签收状态"], "已签收")

        # 交错提交退货异常：只翻转 abnormal，预计到达与签收状态保留
        ret, _, _ = self._confirm_return(wb["id"])
        wb_after = store.find("waybill", wb["id"])
        self.assertTrue(wb_after["abnormal"])
        self.assertEqual(wb_after["预计到达"], eta_after_tracking)
        self.assertEqual(wb_after["签收状态"], "已签收")
        self.assertTrue(marker.source_result("return_goods", ret["id"])["applied"])

    # ── 崩溃恢复：动作已记录但标记看不到时中止，恢复后重投并按两动作编号查询 ──

    def test_crash_between_action_and_marking_then_redeliver(self):
        from app.services.abnormal_marking import marker
        from app.store import store

        wb = self._create_waybill()

        # 事件确认先成功（含交接登记），在运单标记写入时模拟崩溃
        inc, _ = IncidentServiceFactory.create(self, wb["id"], "货损")
        from app.services.incident import IncidentService
        with patch.object(marker, "apply_source", side_effect=RuntimeError("写入中断")):
            with self.assertRaises(RuntimeError):
                IncidentService().run_action(inc["id"], "提交事件")

        # 动作事务已提交：事件确认与交接可查，但运单标记尚未落库
        self.assertEqual(store.find("incident", inc["id"])["status"], "已确认")
        view = marker.source_result("incident", inc["id"])
        self.assertEqual(view["state"], "待落标")
        self.assertFalse(view["applied"])
        self.assertFalse(store.find("waybill", wb["id"]).get("abnormal"))

        # 退货动作交错完成（另一来源），同样先留下待落标交接
        ret_svc = ReturnGoodsServiceFactory()
        ret, _ = ret_svc.create({
            "原运单号": str(wb["id"]), "退货原因": "运输损坏", "退货数量": 1,
        })
        with patch.object(marker, "apply_source", side_effect=RuntimeError("写入中断")):
            with self.assertRaises(RuntimeError):
                ret_svc.service.run_action(ret["id"], "处理退货")
        self.assertEqual(store.find("return_goods", ret["id"])["status"], "已确认")
        self.assertEqual(len([r for r in marker.list_records() if r["state"] == "待落标"]), 2)

        # 恢复：全局重投所有待落标交接
        recovered = marker.recover_pending()
        self.assertEqual(len(recovered), 2)
        self.assertTrue(all(r["state"] == "已落标" for r in recovered))
        self.assertTrue(store.find("waybill", wb["id"]).get("abnormal"))

        # 再分别拿两个原动作编号查询处理结果
        inc_result = marker.source_result("incident", inc["id"])
        ret_result = marker.source_result("return_goods", ret["id"])
        self.assertTrue(inc_result["applied"] and inc_result["waybill_abnormal"])
        self.assertTrue(ret_result["applied"] and ret_result["waybill_abnormal"])
        self.assertIsNotNone(inc_result["applied_at"])
        # 货损事件的完成证据仍可查
        self.assertEqual(store.find("incident", inc["id"])["事件类型"], "货损")

        # 重投一笔退货：幂等，不产生重复交接
        again = marker.apply_source("return_goods", ret["id"])
        self.assertEqual(again["state"], "已落标")
        self.assertEqual(len(marker.list_records()), 2)
        # 并行更新的预计到达（本用例无定位更新则保持原值）仍可查
        self.assertEqual(store.find("waybill", wb["id"])["预计到达"], "2026-12-05 18:00")

    # ── 重试幂等：标记失败后重试仍得到应有标记，不提前承诺运单结果 ──

    def test_retry_after_failure_is_idempotent(self):
        from app.services.abnormal_marking import marker
        from app.services.incident import IncidentService
        from app.store import store

        wb = self._create_waybill()
        inc, _ = IncidentServiceFactory.create(self, wb["id"])
        with patch.object(marker, "apply_source", side_effect=RuntimeError("首次失败")):
            with self.assertRaises(RuntimeError):
                IncidentService().run_action(inc["id"], "提交事件")
        # 失败期间查询不得承诺已落库
        self.assertFalse(marker.source_result("incident", inc["id"])["applied"])
        # 重试（重投）后得到应有标记
        record = marker.apply_source("incident", inc["id"])
        self.assertEqual(record["state"], "已落标")
        self.assertTrue(store.find("waybill", wb["id"]).get("abnormal"))
        # 再次重投幂等
        marker.apply_source("incident", inc["id"])
        self.assertEqual(len(marker.list_records()), 1)

    def test_redeliver_unknown_action_raises_lookup(self):
        from app.services.abnormal_marking import marker
        with self.assertRaises(LookupError):
            marker.apply_source("incident", 123456)
        with self.assertRaises(LookupError):
            marker.apply_source("unknown_module", 1)

    # ── 运营核对路由：直接调用路由函数验证返回契约与错误码 ──

    def test_router_contracts(self):
        from fastapi import HTTPException
        from app.routers import abnormal_marking as router
        from app.services.abnormal_marking import marker

        wb = self._create_waybill()
        inc, _, _ = self._confirm_incident(wb["id"])
        ret, _, _ = self._confirm_return(wb["id"])

        body = router.get_source_result("incident", inc["id"])
        self.assertEqual(body["source_id"], inc["id"])
        self.assertEqual(body["state"], "已落标")
        self.assertTrue(body["waybill_abnormal"])

        redeliver = router.redeliver_source("return_goods", ret["id"])
        self.assertTrue(redeliver["ok"])
        self.assertEqual(redeliver["record"]["state"], "已落标")

        recovered = router.recover_pending()
        self.assertTrue(recovered["ok"])
        listing = router.list_records()
        self.assertEqual(listing["total"], 2)

        # 无交接记录 → 404；未知来源模块 → 404
        with self.assertRaises(HTTPException) as ctx:
            router.get_source_result("incident", 999999)
        self.assertEqual(ctx.exception.status_code, 404)
        with self.assertRaises(HTTPException) as ctx:
            router.get_source_result("bidding", 1)
        self.assertEqual(ctx.exception.status_code, 404)
        with self.assertRaises(HTTPException) as ctx:
            router.redeliver_source("incident", 999999)
        self.assertEqual(ctx.exception.status_code, 404)

        # marker 单例状态与路由一致
        self.assertEqual(marker.source_result("incident", inc["id"])["applied"], True)


# ── 小工厂：让崩溃用例能先建草稿、再单独驱动动作 ──

class IncidentServiceFactory:
    @staticmethod
    def create(testcase, waybill_id, event_type="延误"):
        from app.services.incident import IncidentService
        svc = IncidentService()
        entry, _ = svc.create_entry({
            "事件类型": event_type, "关联运单": str(waybill_id),
            "发生时间": "2026-12-03 08:00",
        })
        return entry, svc


class ReturnGoodsServiceFactory:
    def __init__(self):
        from app.services.return_goods import ReturnGoodsService
        self.service = ReturnGoodsService()

    def create(self, values):
        return self.service.create_entry(values)


if __name__ == "__main__":
    unittest.main()
