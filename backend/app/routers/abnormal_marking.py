"""异常落标运营接口：按原异常动作回执核对来源与运单标记，并支持重投恢复。

- GET  /api/abnormal-marking/sources/{module}/{entry_id} 按动作编号查询落库结果
- POST /api/abnormal-marking/sources/{module}/{entry_id}/redeliver 重投单个动作
- POST /api/abnormal-marking/recover 重投所有待落标交接
- GET  /api/abnormal-marking/records 查看全部交接记录
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.services.abnormal_marking import SOURCES, marker

router = APIRouter(prefix="/api/abnormal-marking", tags=["异常落标"])


def _require_source(module: str) -> str:
    if module not in SOURCES:
        raise HTTPException(
            status_code=404,
            detail=f"未知异常来源模块：{module}（仅支持 incident、return_goods）",
        )
    return module


@router.get("/sources/{module}/{entry_id}")
def get_source_result(module: str, entry_id: int) -> dict:
    """按原异常动作编号核对来源动作及运单标记是否真正落库。"""
    _require_source(module)
    try:
        result = marker.source_result(module, entry_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(
            status_code=404,
            detail=f"{SOURCES[module]['entity']}动作 {entry_id} 尚无异常落标交接记录",
        )
    return result


@router.post("/sources/{module}/{entry_id}/redeliver")
def redeliver_source(module: str, entry_id: int) -> dict:
    """重投指定来源动作的异常写入；已落标时幂等返回原交接。"""
    _require_source(module)
    try:
        record = marker.apply_source(module, entry_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "ok": True,
        "message": "异常标记已重投",
        "record": record,
        "result": marker.source_result(module, entry_id),
    }


@router.post("/recover")
def recover_pending() -> dict:
    """恢复所有「动作已登记但标记未落定」的交接，逐条幂等重投。"""
    records = marker.recover_pending()
    return {
        "ok": True,
        "message": f"已重投{len(records)}条待落标交接",
        "records": records,
    }


@router.get("/records")
def list_records() -> dict:
    """列出全部异常落标交接，供运营追查来源动作与运单标记。"""
    records = marker.list_records()
    return {"total": len(records), "items": records}
