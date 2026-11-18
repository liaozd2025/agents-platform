"""报表模板管理路由。

单份上传同步解析（请求内完成），压缩包与多文件走后台解析：
两者登记的是同一张表、同一个状态机，前端只需要看 ``status``。
"""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel, Field

from yuxi.api.dependencies.auth import get_required_user
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.redis.queue import get_arq_pool
from yuxi.modules.identity.models import User
from yuxi.modules.reports import engine
from yuxi.modules.reports.limits import (
    MAX_UPLOAD_BYTES,
    ReportUploadError,
    split_batch_archive,
)
from yuxi.modules.reports.repositories import templates as repo
from yuxi.modules.reports.services import objects, templates as service
from yuxi.modules.reports.services.parsing import ReportReviewError, type_summary

reports = APIRouter(prefix="/report-templates", tags=["report-templates"])


class ReviewDecision(BaseModel):
    """一条候选锚点的人工结论。"""

    idx: int = Field(description="候选下标，来自模板 candidates[].idx")
    accept: bool = True
    field_key: str | None = None
    by: str = "human"


class ReviewRequest(BaseModel):
    """提交人工审核结果。"""

    decisions: list[ReviewDecision]
    threshold: float | None = None


async def _read_limited(file: UploadFile, *, limit: int = MAX_UPLOAD_BYTES) -> bytes:
    """按上限读取上传内容，超限立即拒绝，不把超大文件整个读进内存。"""
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise ReportUploadError(f"文件超过 {limit // (1024 * 1024)}MB 上限")
    return data


def _detail_payload(template) -> dict:
    """详情响应；类型徽章统计与列表同源，避免两处口径不一致。"""
    payload = template.to_detail()
    payload["type_stats"] = type_summary(payload.get("mapping") or {})
    return payload


@reports.get("")
async def list_report_templates(
    query: str = Query("", description="按名称/医院/标识模糊搜索"),
    status: str = Query("", description="按状态过滤"),
    current_only: bool = Query(True, description="只列各模板的当前版本"),
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: User = Depends(get_required_user),
):
    """列出模板库；默认只返回各模板的当前版本。"""
    async with pg_manager.get_async_session_context() as session:
        items, total = await repo.list_templates(
            session,
            query=query,
            status=status,
            current_only=current_only,
            limit=limit,
            offset=offset,
        )
        payload = []
        for item in items:
            summary = item.to_summary()
            # 类型徽章（禁区/未识别/评分矩阵/不可见机制/缺必填）直接由映射统计给出，
            # 列表页不必再逐条拉详情。
            summary["type_stats"] = type_summary(item.mapping or {})
            payload.append(summary)
    return {"total": total, "items": payload}


@reports.get("/{template_id}")
async def get_report_template(
    template_id: str,
    current_user: User = Depends(get_required_user),
):
    """读取模板详情，含字段清单与待审核候选。"""
    async with pg_manager.get_async_session_context() as session:
        template = await repo.get(session, template_id)
        if template is None:
            raise HTTPException(status_code=404, detail="模板不存在")
        payload = _detail_payload(template)
    # 审核页需要把候选改成标准字段，字典在这里一次性给出，避免前端再猜可用 key。
    payload["dictionary"] = [
        {"key": key, "name": spec.get("name") or key, "type": spec.get("type", "text")}
        for key, spec in engine.field_dict().fields.items()
    ]
    return payload


@reports.post("", status_code=201)
async def upload_report_template(
    file: UploadFile = File(...),
    name: str = Form(""),
    hospital: str = Form(""),
    description: str = Form(""),
    slug: str = Form(""),
    current_user: User = Depends(get_required_user),
):
    """单份上传：登记、存原件并在本次请求内完成解析。"""
    try:
        data = await _read_limited(file)
        async with pg_manager.get_async_session_context() as session:
            template = await service.create_template(
                session,
                data=data,
                filename=file.filename or "template.docx",
                name=name or None,
                hospital=hospital or None,
                description=description or None,
                slug=slug or None,
                created_by=current_user.username,
            )
            return _detail_payload(template)
    except ReportUploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@reports.post("/batch", status_code=202)
async def upload_report_templates_batch(
    files: list[UploadFile] = File(...),
    current_user: User = Depends(get_required_user),
):
    """批量上传：只登记与保存原件，解析交给 worker 逐份推进。"""
    items: list[tuple[str, bytes]] = []
    try:
        for file in files:
            data = await _read_limited(file, limit=MAX_UPLOAD_BYTES * 5)
            if (file.filename or "").lower().endswith(".zip"):
                items.extend(split_batch_archive(data, filename=file.filename or ""))
            else:
                items.append((file.filename or "template.docx", data))
    except ReportUploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    async with pg_manager.get_async_session_context() as session:
        created, rejected = await service.register_batch(
            session, items, created_by=current_user.username
        )
        template_ids = [template.id for template in created]

    if template_ids:
        pool = await get_arq_pool()
        await pool.enqueue_job("process_report_template_parse", template_ids)

    return {
        "accepted": len(template_ids),
        "rejected": rejected,
        "template_ids": template_ids,
    }


@reports.post("/{template_id}/review")
async def review_report_template(
    template_id: str,
    payload: ReviewRequest,
    current_user: User = Depends(get_required_user),
):
    """提交人工审核结论并重算映射。"""
    try:
        async with pg_manager.get_async_session_context() as session:
            template = await repo.get(session, template_id)
            if template is None:
                raise HTTPException(status_code=404, detail="模板不存在")
            template = await service.review_template(
                session,
                template,
                [decision.model_dump() for decision in payload.decisions],
                threshold=payload.threshold,
            )
            return _detail_payload(template)
    except ReportReviewError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@reports.post("/{template_id}/reparse", status_code=202)
async def reparse_report_template(
    template_id: str,
    current_user: User = Depends(get_required_user),
):
    """重新解析一份模板；用于解析失败或长期停留 pending 的记录。"""
    async with pg_manager.get_async_session_context() as session:
        template = await repo.get(session, template_id)
        if template is None:
            raise HTTPException(status_code=404, detail="模板不存在")
        if template.status not in ("pending", "failed"):
            raise HTTPException(status_code=409, detail=f"当前状态 {template.status} 不需要重新解析")
        template.status = "pending"
        template.error = None
    pool = await get_arq_pool()
    await pool.enqueue_job("process_report_template_parse", [template_id])
    return {"accepted": True, "template_id": template_id}


@reports.get("/{template_id}/download")
async def download_report_template(
    template_id: str,
    current_user: User = Depends(get_required_user),
):
    """下载模板原件。"""
    async with pg_manager.get_async_session_context() as session:
        template = await repo.get(session, template_id)
        if template is None:
            raise HTTPException(status_code=404, detail="模板不存在")
        filename, object_key = template.source_filename, template.object_key
    try:
        data = await objects.read_template(object_key)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=f"模板原件不可读：{exc}") from exc
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


@reports.delete("/{template_id}", status_code=204)
async def delete_report_template(
    template_id: str,
    current_user: User = Depends(get_required_user),
):
    """删除模板记录；原件在没有其它记录引用时一并回收。"""
    async with pg_manager.get_async_session_context() as session:
        template = await repo.get(session, template_id)
        if template is None:
            raise HTTPException(status_code=404, detail="模板不存在")
        await service.delete_template(session, template)
    return Response(status_code=204)
