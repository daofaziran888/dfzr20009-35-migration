"""统一资源接口：查询、导出、登记和动作按模块 key 分派到领域服务。"""
from __future__ import annotations

import csv
import io
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.schemas import ActionPayload, ActionResult, EntryPayload, PageResult
from app.services import service_for

router = APIRouter(prefix="/api", tags=["业务资源"])


def require_service(module: str):
    service = service_for(module)
    if service is None:
        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    return service


@router.get("/{module}", response_model=PageResult[dict])
def list_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> PageResult[dict]:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, total = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=page, size=size)
    return PageResult(items=items, total=total, page=page, size=size)


@router.get("/{module}/export")
def export_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> StreamingResponse:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, _ = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=1, size=1_000_000)
    output = io.StringIO()
    output.write("\ufeff")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["id", *service.LIST_FIELDS, "status"])
    for item in items:
        values = [item.get("id"), *(item.get(field, "") for field in service.LIST_FIELDS),
                  item.get("status", "")]
        writer.writerow([
            "'" + str(value) if str(value or "").startswith(("=", "+", "-", "@")) else value
            for value in values
        ])
    return StreamingResponse(
        iter([output.getvalue()]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{module}.csv"'},
    )


@router.get("/{module}/{entry_id}", response_model=dict)
def get_entry(module: str, entry_id: str) -> dict[str, Any]:
    service = require_service(module)
    # 展览排期可以按原登记编号回查；其他模块仍只接受数字 id。
    entry = service.get_entry(service.resolve(entry_id))
    if entry is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY} {entry_id} 不存在或已归档")
    return entry


@router.post("/{module}", response_model=ActionResult)
def create_entry(module: str, payload: EntryPayload) -> ActionResult:
    service = require_service(module)
    entry, missing = service.create_entry(payload.values)
    if missing:
        return ActionResult(ok=False, message=f"缺少必填字段：{'、'.join(missing)}")
    return ActionResult(ok=True, message=f"{service.ENTITY}已登记", entry=entry)


@router.post("/{module}/{entry_id}/actions", response_model=ActionResult)
def run_action(module: str, entry_id: str, payload: ActionPayload) -> ActionResult:
    service = require_service(module)
    entry, message = service.run_action(entry_id, payload.action.strip(), payload.values)
    return ActionResult(ok=entry is not None, message=message, entry=entry)


@router.get("/{module}/{entry_id}/history", response_model=dict)
def get_history(module: str, entry_id: str) -> dict[str, Any]:
    """已结束/已迁移记录的回查：原文字、展期版本和借出结果。"""
    service = require_service(module)
    history = getattr(service, "history", None)
    if history is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY}不支持历史回查")
    payload, message = history(entry_id)
    if payload is None:
        raise HTTPException(status_code=404, detail=message)
    return payload


@router.get("/{module}/{entry_id}/periods", response_model=dict)
def get_periods(module: str, entry_id: str) -> dict[str, Any]:
    service = require_service(module)
    versions = getattr(service, "versions", None)
    if versions is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY}不支持展期版本查询")
    payload, message = versions(entry_id)
    if payload is None:
        raise HTTPException(status_code=404, detail=message)
    return payload


@router.get("/{module}/{entry_id}/loans", response_model=dict)
def get_loans(module: str, entry_id: str) -> dict[str, Any]:
    service = require_service(module)
    options = getattr(service, "loan_options", None)
    if options is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY}不支持借出登记")
    payload, message = options(_as_int(entry_id))
    if payload is None:
        raise HTTPException(status_code=404, detail=message)
    return payload


@router.post("/{module}/by-code/{registration_no}/actions", response_model=ActionResult)
def run_action_by_code(module: str, registration_no: str, payload: ActionPayload) -> ActionResult:
    """切换中断后用原登记编号继续确认，不要求前端知道内部自增 id。"""
    service = require_service(module)
    entry, message = service.run_action(registration_no, payload.action.strip(), payload.values)
    return ActionResult(ok=entry is not None, message=message, entry=entry)


def _as_int(value: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="记录编号必须是数字 id")
