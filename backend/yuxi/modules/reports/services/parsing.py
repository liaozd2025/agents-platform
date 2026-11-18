"""模板解析与审核重算的唯一入口。

解析是纯 CPU 的 lxml 操作，必须放到线程里跑，否则会阻塞整个事件循环。
同步上传与异步批量都调用同一个 ``parse_and_finalize``：前者在请求内等待，
后者由 worker 推进，状态机与错误处理只有一份。
"""

from __future__ import annotations

import asyncio
import os
import tempfile

from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.infrastructure.observability.logging import logger
from yuxi.modules.reports import engine
from yuxi.modules.reports.models import ReportTemplate
from yuxi.modules.reports.repositories import templates as repo
from yuxi.modules.reports.services import objects


class ReportReviewError(ValueError):
    """人工审核决策与当前模板候选不匹配。"""


def _with_temp_file(data: bytes) -> str:
    """把模板字节落成临时文件；引擎按路径打开 docx，调用方负责清理。"""
    handle = tempfile.NamedTemporaryFile(suffix=".docx", delete=False)
    try:
        handle.write(data)
        return handle.name
    finally:
        handle.close()


def _normalize_source(
    mapping: dict, *, object_key: str, filename: str, digest: str, size: int
) -> dict:
    """把引擎写的本地临时路径换成对象存储地址，避免持久化无意义的临时路径。"""
    mapping["source"] = {
        "path": f"minio://{objects.BUCKET}/{object_key}",
        "filename": filename,
        "sha256": digest,
        "size": size,
    }
    return mapping


def _needs_review(candidates: list[dict]) -> int:
    """统计仍需人工确认的候选数量。"""
    return sum(
        1
        for item in candidates
        if (item.get("policy") or "auto") == "review" and not item.get("reviewed")
    )


def _summarize(mapping: dict, candidates: list[dict]) -> dict[str, int | float | None]:
    """从引擎 mapping 算出列表页需要的规模指标。"""
    fields = mapping.get("fields") or []
    return {
        "field_count": len(fields),
        "filled_slots": sum(len(field.get("locs") or []) for field in fields),
        "coverage": (mapping.get("stats") or {}).get("coverage"),
        "review_count": _needs_review(candidates),
    }


def type_summary(mapping: dict) -> dict:
    """列表页类型徽章需要的计数；类型名在服务端解析，前端不再自带一份枚举。

    没有 mapping 的记录（pending / failed）返回全零，列表照样能渲染，
    不必让前端为“还没解析”多写一套分支。
    """
    stats = mapping.get("stats") or {}
    by_slot = stats.get("by_slot") or {}
    top_slots = [
        {"name": engine.slot_label(slot), "count": count}
        for slot, count in sorted(by_slot.items(), key=lambda item: -item[1])[:3]
    ]
    return {
        "blocked": stats.get("non_fillable", 0),
        "unknown_slot": by_slot.get("unknown", 0),
        "regions": stats.get("regions", 0),
        "matrix_rows": stats.get("matrix_rows", 0),
        "form_kinds": stats.get("forms") or {},
        "required_missing": stats.get("required_missing") or [],
        "top_slots": top_slots,
    }


def _analyze_sync(data: bytes, template_id: str, threshold: float) -> tuple[dict, list[dict]]:
    """同步解析一份模板，返回引擎 mapping 与带下标的候选明细。"""
    path = _with_temp_file(data)
    try:
        return engine.register_with_candidates(path, template_id, threshold=threshold)
    finally:
        os.unlink(path)


def _recompose_sync(
    data: bytes, mapping: dict, decisions: list[dict], threshold: float
) -> tuple[dict, list[dict]]:
    """按人工决策重算映射；候选必须与解析时取自同一份文档。"""
    path = _with_temp_file(data)
    try:
        parts = engine.read_parts(path)
        if not parts:
            raise ReportReviewError("模板文件无法解析，请重新上传")
        dictionary = engine.field_dict()
        candidates = engine.extract_candidates(parts, dictionary)
        decision_map = {str(d["idx"]): d for d in decisions if d.get("idx") is not None}
        unknown = [idx for idx in decision_map if not idx.isdigit() or int(idx) >= len(candidates)]
        if unknown:
            raise ReportReviewError(f"审核条目不在此模板的候选中：{', '.join(sorted(unknown))}")
        composed = engine.compose_mapping(
            candidates,
            dictionary,
            mapping.get("template_id") or "",
            path,
            mapping.get("fingerprint") or {},
            threshold,
            decisions=decision_map,
            parts=parts,
        )
        payload: list[dict] = []
        for index, candidate in enumerate(candidates):
            item = candidate.to_dict()
            item["idx"] = index
            payload.append(item)
        return composed, payload
    finally:
        os.unlink(path)


async def parse_and_finalize(
    session: AsyncSession, template: ReportTemplate, *, threshold: float | None = None
) -> ReportTemplate:
    """解析模板并落库；失败只标记该条记录，不影响同批其它模板。"""
    resolved_threshold = engine.DEFAULT_THRESHOLD if threshold is None else threshold
    template.status = "parsing"
    await session.flush()

    try:
        data = await objects.read_template(template.object_key)
        mapping, candidates = await asyncio.to_thread(
            _analyze_sync, data, f"{template.slug}_v{template.version}", resolved_threshold
        )
    except Exception as exc:  # 单份模板的解析失败必须落成可见状态，不能静默
        logger.warning("报表模板解析失败 template_id=%s: %s", template.id, exc)
        return await repo.mark_failed(session, template, str(exc))

    stats = _summarize(mapping, candidates)
    mapping = _normalize_source(
        mapping,
        object_key=template.object_key,
        filename=template.source_filename,
        digest=template.template_sha256,
        size=template.size_bytes,
    )
    return await repo.save_parsed(
        session,
        template,
        mapping=mapping,
        candidates=candidates,
        fingerprint=mapping.get("fingerprint") or {},
        status="review" if stats["review_count"] else "ready",
        **stats,
    )


async def apply_review(
    session: AsyncSession,
    template: ReportTemplate,
    decisions: list[dict],
    *,
    threshold: float | None = None,
) -> ReportTemplate:
    """应用人工审核决策并重算映射；决策与候选不一致时显式失败。"""
    resolved_threshold = engine.DEFAULT_THRESHOLD if threshold is None else threshold
    current_version = engine.field_dict_version()
    if template.field_dict_version and template.field_dict_version != current_version:
        raise ReportReviewError("字段字典已升级，请删除该模板后重新上传注册")

    data = await objects.read_template(template.object_key)
    mapping, candidates = await asyncio.to_thread(
        _recompose_sync, data, template.mapping or {}, decisions, resolved_threshold
    )
    # 分批审核时不能丢掉上一轮已确认的结论，否则待审数会倒回去。
    reviewed = {item.get("idx") for item in (template.candidates or []) if item.get("reviewed")}
    reviewed.update(
        decision.get("idx") for decision in decisions if decision.get("idx") is not None
    )
    for item in candidates:
        item["reviewed"] = item.get("idx") in reviewed

    stats = _summarize(mapping, candidates)
    mapping = _normalize_source(
        mapping,
        object_key=template.object_key,
        filename=template.source_filename,
        digest=template.template_sha256,
        size=template.size_bytes,
    )
    return await repo.save_review(
        session,
        template,
        mapping=mapping,
        candidates=candidates,
        status="review" if stats["review_count"] else "ready",
        field_count=stats["field_count"],
        filled_slots=stats["filled_slots"],
        review_count=stats["review_count"],
    )
