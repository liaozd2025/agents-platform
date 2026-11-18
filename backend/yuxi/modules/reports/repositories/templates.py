"""报表模板的持久化查询与写入。

本模块是 ``report_templates`` 的唯一持久化出口；服务层不得直接拼 SQL，
路由层不得持有 ORM 对象跨请求使用。
"""

from __future__ import annotations

import uuid
from typing import Any, Sequence

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.reports.models import ReportTemplate


def new_template_id() -> str:
    """生成模板记录 ID。"""
    return f"rt_{uuid.uuid4().hex[:12]}"


async def get(session: AsyncSession, template_id: str) -> ReportTemplate | None:
    """按 ID 读取一条模板记录。"""
    return await session.get(ReportTemplate, template_id)


async def get_current_by_slug(session: AsyncSession, slug: str) -> ReportTemplate | None:
    """读取某 slug 的当前版本。"""
    result = await session.execute(
        select(ReportTemplate).where(
            ReportTemplate.slug == slug,
            ReportTemplate.is_current.is_(True),
        )
    )
    return result.scalars().first()


async def list_templates(
    session: AsyncSession,
    *,
    query: str = "",
    status: str = "",
    current_only: bool = True,
    limit: int = 100,
    offset: int = 0,
) -> tuple[Sequence[ReportTemplate], int]:
    """分页列出模板；默认只列各 slug 的当前版本。"""
    conditions = []
    if query.strip():
        pattern = f"%{query.strip()}%"
        conditions.append(
            ReportTemplate.name.ilike(pattern)
            | ReportTemplate.hospital.ilike(pattern)
            | ReportTemplate.slug.ilike(pattern)
        )
    if status:
        conditions.append(ReportTemplate.status == status)
    if current_only:
        conditions.append(ReportTemplate.is_current.is_(True))

    base = select(ReportTemplate)
    counter = select(func.count()).select_from(ReportTemplate)
    for condition in conditions:
        base = base.where(condition)
        counter = counter.where(condition)

    total = int((await session.execute(counter)).scalar() or 0)
    rows = await session.execute(
        base.order_by(ReportTemplate.updated_at.desc(), ReportTemplate.id).limit(limit).offset(offset)
    )
    return rows.scalars().all(), total


async def list_versions(session: AsyncSession, slug: str) -> Sequence[ReportTemplate]:
    """列出某 slug 的全部版本，新版本在前。"""
    rows = await session.execute(
        select(ReportTemplate)
        .where(ReportTemplate.slug == slug)
        .order_by(ReportTemplate.version.desc())
    )
    return rows.scalars().all()


async def next_version(session: AsyncSession, slug: str) -> int:
    """返回某 slug 的下一个版本号。"""
    current_max = await session.scalar(
        select(func.max(ReportTemplate.version)).where(ReportTemplate.slug == slug)
    )
    return int(current_max or 0) + 1


async def find_by_sha256(
    session: AsyncSession, template_sha256: str, *, current_only: bool = True
) -> Sequence[ReportTemplate]:
    """按原件内容哈希查找已有记录，用于跨 slug 复用对象与幂等判断。"""
    statement = select(ReportTemplate).where(ReportTemplate.template_sha256 == template_sha256)
    if current_only:
        statement = statement.where(ReportTemplate.is_current.is_(True))
    rows = await session.execute(statement.order_by(ReportTemplate.created_at.desc()))
    return rows.scalars().all()


async def create(
    session: AsyncSession,
    *,
    slug: str,
    version: int,
    name: str,
    source_filename: str,
    template_sha256: str,
    object_key: str,
    size_bytes: int,
    hospital: str | None = None,
    description: str | None = None,
    field_dict_version: str | None = None,
    created_by: str | None = None,
    status: str = "pending",
) -> ReportTemplate:
    """登记一条模板记录；同一 slug 只保留最新版本为当前版本。"""
    await session.execute(
        update(ReportTemplate)
        .where(ReportTemplate.slug == slug, ReportTemplate.is_current.is_(True))
        .values(is_current=False)
    )
    template = ReportTemplate(
        id=new_template_id(),
        slug=slug,
        version=version,
        is_current=True,
        name=name,
        hospital=hospital,
        description=description,
        source_filename=source_filename,
        template_sha256=template_sha256,
        object_key=object_key,
        size_bytes=size_bytes,
        mapping={},
        candidates=[],
        field_dict_version=field_dict_version,
        status=status,
        created_by=created_by,
    )
    session.add(template)
    await session.flush()
    return template


async def save_parsed(
    session: AsyncSession,
    template: ReportTemplate,
    *,
    mapping: dict[str, Any],
    candidates: list[dict[str, Any]],
    fingerprint: dict[str, Any] | None,
    status: str,
    field_count: int,
    filled_slots: int,
    coverage: float | None,
    review_count: int,
) -> ReportTemplate:
    """落解析结果；解析产出与状态在同一次提交里生效。"""
    template.mapping = mapping
    template.candidates = candidates
    template.fingerprint = fingerprint
    template.status = status
    template.error = None
    template.field_count = field_count
    template.filled_slots = filled_slots
    template.coverage = coverage
    template.review_count = review_count
    await session.flush()
    return template


async def save_review(
    session: AsyncSession,
    template: ReportTemplate,
    *,
    mapping: dict[str, Any],
    candidates: list[dict[str, Any]],
    status: str,
    field_count: int,
    filled_slots: int,
    review_count: int,
) -> ReportTemplate:
    """落人工审核结果：映射与状态必须一起变，避免"审核过了但映射没换"。"""
    template.mapping = mapping
    template.candidates = candidates
    template.status = status
    template.field_count = field_count
    template.filled_slots = filled_slots
    template.review_count = review_count
    await session.flush()
    return template


async def mark_failed(session: AsyncSession, template: ReportTemplate, error: str) -> ReportTemplate:
    """记录解析失败原因，保留记录供人工重试或删除。"""
    template.status = "failed"
    template.error = error[:2000]
    await session.flush()
    return template


async def delete(session: AsyncSession, template: ReportTemplate) -> None:
    """删除一条模板记录；同 slug 仍有其它版本时提升最新的为当前版本。"""
    slug, is_current = template.slug, template.is_current
    await session.delete(template)
    await session.flush()
    if not is_current:
        return
    latest = await session.scalar(
        select(ReportTemplate)
        .where(ReportTemplate.slug == slug)
        .order_by(ReportTemplate.version.desc())
        .limit(1)
    )
    if latest is not None:
        latest.is_current = True
        await session.flush()


async def count_object_references(session: AsyncSession, object_key: str) -> int:
    """统计还有多少条记录引用同一个对象，供删除原件前判断。"""
    return int(
        await session.scalar(
            select(func.count()).select_from(ReportTemplate).where(ReportTemplate.object_key == object_key)
        )
        or 0
    )
