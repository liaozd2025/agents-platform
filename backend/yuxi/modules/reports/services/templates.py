"""报表模板的业务编排：上传登记、批量登记、审核、删除与填充。

路由层只做请求转换，所有状态迁移都收在这里；对象存储与数据库的先后顺序
固定为「先落原件、再落记录」，任何一步失败都不会留下指向空文件的记录。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import tempfile
from typing import Any, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.infrastructure.observability.logging import logger
from yuxi.modules.reports import engine
from yuxi.modules.reports.limits import ReportUploadError, inspect_docx
from yuxi.modules.reports.models import ReportTemplate
from yuxi.modules.reports.repositories import templates as repo
from yuxi.modules.reports.services import objects
from yuxi.modules.reports.services.parsing import apply_review, parse_and_finalize


def slugify(filename: str) -> str:
    """把文件名收敛成稳定的模板标识；中文保留，其余符号压成连字符。"""
    stem = os.path.splitext(os.path.basename(filename or ""))[0]
    cleaned = re.sub(r"[\s\u3000]+", "-", stem.strip())
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "", cleaned)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")
    return (cleaned or "template")[:120]


def content_sha256(data: bytes) -> str:
    """模板原件的 SHA-256。"""
    return hashlib.sha256(data).hexdigest()


async def _register_one(
    session: AsyncSession,
    *,
    data: bytes,
    filename: str,
    name: str | None = None,
    hospital: str | None = None,
    description: str | None = None,
    slug: str | None = None,
    created_by: str | None = None,
) -> tuple[ReportTemplate, bool]:
    """登记一条模板记录并写入原件，返回 (记录, 是否新建)。"""
    digest = content_sha256(data)
    resolved_slug = (slug or slugify(filename)).strip() or slugify(filename)
    resolved_name = (name or os.path.splitext(os.path.basename(filename))[0] or resolved_slug)[:200]

    current = await repo.get_current_by_slug(session, resolved_slug)
    if current is not None and current.template_sha256 == digest:
        # 同一个模板、同一份字节：按幂等处理，不新建版本也不重跑解析。
        return current, False

    version = await repo.next_version(session, resolved_slug)
    object_key = await objects.put_template(data, digest, name=resolved_name, hospital=hospital or "")
    template = await repo.create(
        session,
        slug=resolved_slug,
        version=version,
        name=resolved_name,
        hospital=hospital,
        description=description,
        source_filename=os.path.basename(filename) or f"{resolved_slug}.docx",
        template_sha256=digest,
        object_key=object_key,
        size_bytes=len(data),
        field_dict_version=engine.field_dict_version(),
        created_by=created_by,
    )
    return template, True


async def create_template(
    session: AsyncSession,
    *,
    data: bytes,
    filename: str,
    name: str | None = None,
    hospital: str | None = None,
    description: str | None = None,
    slug: str | None = None,
    created_by: str | None = None,
    threshold: float | None = None,
) -> ReportTemplate:
    """同步上传：登记、存原件并在当前请求内完成解析。"""
    inspect_docx(data, filename=filename)
    template, is_new = await _register_one(
        session,
        data=data,
        filename=filename,
        name=name,
        hospital=hospital,
        description=description,
        slug=slug,
        created_by=created_by,
    )
    if is_new and template.status == "pending":
        template = await parse_and_finalize(session, template, threshold=threshold)
    return template


async def register_batch(
    session: AsyncSession,
    items: Sequence[tuple[str, bytes]],
    *,
    created_by: str | None = None,
) -> tuple[list[ReportTemplate], list[dict[str, str]]]:
    """批量登记：只建记录与原件，解析交给 worker；单份不合格不影响其它份。"""
    created: list[ReportTemplate] = []
    rejected: list[dict[str, str]] = []
    for filename, data in items:
        try:
            inspect_docx(data, filename=filename)
        except ReportUploadError as exc:
            rejected.append({"filename": filename, "reason": str(exc)})
            continue
        try:
            template, is_new = await _register_one(
                session, data=data, filename=filename, created_by=created_by
            )
            if is_new:
                created.append(template)
        except Exception as exc:  # 单份登记失败不能让整批回滚
            logger.warning("报表模板登记失败 filename=%s: %s", filename, exc)
            rejected.append({"filename": filename, "reason": str(exc)})
    return created, rejected


async def review_template(
    session: AsyncSession,
    template: ReportTemplate,
    decisions: list[dict[str, Any]],
    *,
    threshold: float | None = None,
) -> ReportTemplate:
    """应用人工审核结果。"""
    return await apply_review(session, template, decisions, threshold=threshold)


async def delete_template(session: AsyncSession, template: ReportTemplate) -> None:
    """删除模板记录，并在没有其它记录引用时回收原件。"""
    object_key = template.object_key
    await repo.delete(session, template)
    await session.flush()
    if await repo.count_object_references(session, object_key):
        return
    try:
        await objects.delete_template(object_key)
    except Exception as exc:  # 记录已删；对象回收失败留给后续清理，不回滚业务结果
        logger.warning("报表模板原件回收失败 key=%s: %s", object_key, exc)


def _fill_sync(template_path: str, mapping: dict, data: dict, out_path: str, strict: bool) -> dict:
    """同步填充，供线程调用。"""
    return engine.fill(template_path, mapping, data, out_path, fd=engine.field_dict(), strict=strict)


async def fill_template(
    session: AsyncSession,
    template: ReportTemplate,
    data: dict[str, Any],
    *,
    out_path: str,
    strict: bool = True,
) -> dict[str, Any]:
    """按模板映射填充数据并写出文档，返回引擎回执。"""
    if template.status != "ready":
        raise ReportUploadError(f"模板当前状态为 {template.status}，不能用于填充")
    if not os.path.isdir(os.path.dirname(out_path)):
        os.makedirs(os.path.dirname(out_path), exist_ok=True)

    payload = await objects.read_template(template.object_key)
    source = tempfile.NamedTemporaryFile(suffix=".docx", delete=False)
    try:
        source.write(payload)
        source.close()
        receipt = await asyncio.to_thread(
            _fill_sync, source.name, template.mapping or {}, data, out_path, strict
        )
    finally:
        os.unlink(source.name)
    return receipt
