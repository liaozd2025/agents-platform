"""报表模板库工具：列模板、看字段、按模板填充。

模板库是「选模板」而不是「每次上传解析」的入口：登记、解析、人工审核在
模板管理侧完成，Agent 只做三件事——找模板、看它要哪些字段、把数据填进去。

数据来源约束由工具描述给出：字段值必须来自事实表、知识库原文或用户提供，
不允许模型凭记忆编造；缺项留空并如实回报，由使用者补齐。
"""

from __future__ import annotations

import asyncio
import os
import re
import tempfile
from typing import Any

from langgraph.prebuilt.tool_node import ToolRuntime
from pydantic import BaseModel, Field

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.extensions.tools.builtin.file_context import resolve_file_context
from yuxi.modules.extensions.tools.registry import tool
from yuxi.modules.reports import engine
from yuxi.modules.reports.limits import ReportUploadError
from yuxi.modules.reports.models import ReportTemplate
from yuxi.modules.reports.repositories import templates as repo
from yuxi.modules.reports.services import objects as report_objects
from yuxi.modules.reports.values import parallel_candidates
from yuxi.modules.workspace.filesystem import Workspace
from yuxi.modules.workspace.runtime_paths import runtime_workdir_path
from yuxi.modules.workspace.workdir import Workdir

_FILLABLE_STATUS = "ready"
_UNSAFE_NAME = re.compile(r"[\\/:*?\"<>|\r\n]")


class ListReportTemplatesInput(BaseModel):
    """列出模板库的输入。"""

    query: str = Field(default="", description="按模板名称、医院或标识模糊搜索；为空时列出全部")


class GetReportTemplateInput(BaseModel):
    """查看模板字段清单的输入。"""

    template: str = Field(description="模板 ID、标识（slug）或名称")


class FillReportTemplateInput(BaseModel):
    """按模板填充数据的输入。"""

    template: str = Field(description="模板 ID、标识（slug）或名称，必须是审核通过可填充的模板")
    data: dict[str, Any] = Field(
        description="要写入表单的数据，键用字段 key 或字段中文名均可；未提供的字段会留空"
    )
    filename: str = Field(default="", description="输出文件名；为空时用「模板名.docx」")


def _summary(template: ReportTemplate) -> dict[str, Any]:
    """工具可见的模板摘要，只保留选择所需信息。"""
    return {
        "id": template.id,
        "slug": template.slug,
        "name": template.name,
        "hospital": template.hospital,
        "description": template.description,
        "version": template.version,
        "status": template.status,
        "field_count": template.field_count,
        "review_count": template.review_count,
    }


def _field_list(template: ReportTemplate) -> list[dict[str, Any]]:
    """展开模板已绑定字段，附带字典里的中文名、类型与必填标记。"""
    dictionary = engine.field_dict()
    fields: list[dict[str, Any]] = []
    for item in (template.mapping or {}).get("fields", []):
        key = item.get("key", "")
        spec = dictionary.spec(key)
        labels = [loc.get("label") for loc in item.get("locs", []) if loc.get("label")]
        fields.append(
            {
                "key": key,
                "name": spec.get("name") or (labels[0] if labels else key),
                "type": spec.get("type", "text"),
                "required": bool(spec.get("required")),
                "options": spec.get("options") or [],
                "slots": len(item.get("locs") or []),
            }
        )
    return fields


async def _resolve_template(session, reference: str) -> tuple[ReportTemplate | None, list[ReportTemplate]]:
    """按 ID、标识、名称依次定位模板；定位不唯一时把候选交回给模型确认。"""
    value = (reference or "").strip()
    if not value:
        return None, []

    template = await repo.get(session, value)
    if template is not None:
        return template, []

    current = await repo.get_current_by_slug(session, value)
    if current is not None:
        return current, []

    items, _ = await repo.list_templates(session, query=value, current_only=True, limit=20)
    exact = [item for item in items if item.name == value or item.slug == value]
    if len(exact) == 1:
        return exact[0], []
    return None, list(items)


@tool(
    category="builtin",
    tags=["报表", "模板"],
    display_name="列出报表模板",
    args_schema=ListReportTemplatesInput,
)
async def list_report_templates(query: str = "") -> Any:
    """列出报表模板库中已登记的表单模板。

    用这个工具挑选要填写的模板，拿到模板名称与标识后，再用
    get_report_template 查看该模板需要哪些字段。

    只应使用状态为 ready 的模板填写；其它状态说明模板尚未解析或有人在审核，
    此时应告知用户该模板暂不可用，不要自行改用它。

    Args:
        query: 按模板名称、医院或标识模糊搜索；为空时列出全部

    Returns:
        模板摘要列表，含名称、标识、适用医院、状态与字段数量
    """
    async with pg_manager.get_async_session_context() as session:
        items, total = await repo.list_templates(
            session, query=query, current_only=True, limit=100
        )
    return {
        "total": total,
        "items": [
            {**_summary(item), "fillable": item.status == _FILLABLE_STATUS} for item in items
        ],
    }


@tool(
    category="builtin",
    tags=["报表", "模板"],
    display_name="查看报表模板字段",
    args_schema=GetReportTemplateInput,
)
async def get_report_template(template: str) -> Any:
    """查看某个报表模板已绑定的字段清单。

    填写前先用本工具确认模板需要哪些字段：返回每个字段的 key、中文名、类型、
    是否必填与可选项。向 fill_report_template 传数据时，键用 key 或中文名都可以。

    Args:
        template: 模板 ID、标识（slug）或名称

    Returns:
        模板摘要与字段清单；模板不存在或匹配到多份时返回候选供确认
    """
    async with pg_manager.get_async_session_context() as session:
        found, candidates = await _resolve_template(session, template)
        if found is None:
            if candidates:
                return {
                    "error": "匹配到多个模板，请指定其中一个的标识",
                    "candidates": [_summary(item) for item in candidates],
                }
            return {"error": f"没有找到模板：{template}"}
        payload = {
            **_summary(found),
            "fillable": found.status == _FILLABLE_STATUS,
            "fields": _field_list(found),
        }
        if found.status == "review":
            payload["hint"] = f"该模板还有 {found.review_count} 条字段待人工审核，审核通过后才能填充"
        return payload


def _safe_filename(name: str, fallback: str) -> str:
    """把输出文件名收敛到单层文件名，避免路径穿越与非法字符。"""
    stem = os.path.splitext(os.path.basename(name or ""))[0]
    cleaned = _UNSAFE_NAME.sub("_", stem).strip(" .")
    return f"{cleaned or fallback}.docx"


def _write_artifact(workdir: Workdir, scope_path: str, payload: bytes) -> None:
    """把生成的文件原子写入 Workdir 的 outputs；目录不存在时先建。"""
    try:
        workdir.stat("/outputs")
    except (FileNotFoundError, ValueError):
        try:
            workdir.create_directory("/", "outputs")
        except FileExistsError:
            pass
    workdir.workspace.replace_authorized_file(workdir.resolve_path(scope_path), payload)


def _fill_sync(template_bytes: bytes, mapping: dict, data: dict, out_path: str) -> dict:
    """在临时目录里完成填充；引擎按路径读写，线程内不用碰事件循环。"""
    with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as handle:
        handle.write(template_bytes)
        source_path = handle.name
    try:
        return engine.fill(
            source_path, mapping, data, out_path, fd=engine.field_dict(), strict=True
        )
    finally:
        os.unlink(source_path)


@tool(
    category="builtin",
    tags=["报表", "模板"],
    display_name="按模板填充报表",
    args_schema=FillReportTemplateInput,
)
async def fill_report_template(
    template: str,
    data: dict,
    runtime: ToolRuntime,
    filename: str = "",
) -> Any:
    """把数据填入报表模板，生成一份填好的 Word 文档。

    使用前提：模板必须是审核通过（ready）状态。先用 get_report_template 确认
    字段清单，再把数据按字段 key 或中文名传进来。

    数据纪律（必须遵守）：
    1. 产品事实类字段只用 query_product_facts 的结果，缺项才用知识库原文核对补足
    2. 不允许凭模型记忆编造数值、日期、批号、价格；查不到就省略该键，不要传空字符串
    3. 一个字段只放一个值：事实表里并列多档包装规格（"…、…、"）或多个剂型时，
       先向用户确认本次申报的是哪一款，再把那一个值传进来；拼接多个候选会被
       工具拒绝（超长还会被截断成半截值）
    4. 申请理由、必要性等说明性字段可以基于已查到的证据组织文字，但每个值控制在
       200 字内，需要引用时用中文引号「」，不要在值里写英文双引号，否则参数 JSON
       会解析失败、整轮作废
    5. 人工审批、签字、盖章类栏位一律不填

    Args:
        template: 模板 ID、标识（slug）或名称
        data: 字段数据，键为字段 key 或中文名
        filename: 输出文件名，为空时用模板名；扩展名固定为 .docx

    Returns:
        生成文档的沙盒路径与填充回执：写入成功的字段、缺数据被跳过的字段、
        类型告警与未识别的输入键
    """
    if runtime is None:
        raise ValueError("缺少运行上下文")
    uid, workdir_relative_path = resolve_file_context(runtime)

    async with pg_manager.get_async_session_context() as session:
        found, candidates = await _resolve_template(session, template)
        if found is None:
            if candidates:
                return {
                    "error": "匹配到多个模板，请指定其中一个的标识",
                    "candidates": [_summary(item) for item in candidates],
                }
            return {"error": f"没有找到模板：{template}"}
        if found.status != _FILLABLE_STATUS:
            return {
                "error": f"模板当前状态为 {found.status}，不能填充",
                "review_count": found.review_count,
                "hint": "待审核模板需先在模板库完成字段确认" if found.status == "review" else found.error,
            }
        template_id, mapping = found.id, dict(found.mapping or {})
        template_object_key = found.object_key

    # 并列候选先拦下：多个规格拼成一段会被引擎按上限硬切，文档里只剩半截值。
    fd = engine.field_dict()
    ambiguous = parallel_candidates(fd, data)
    if ambiguous:
        return {
            "error": "字段里并列了多个候选值，文档未生成",
            "fields": [
                {"key": key, "name": fd.spec(key).get("name", key), "candidates": values}
                for key, values in ambiguous.items()
            ],
            "hint": "先向用户确认本次用哪一个值，再只传那一个；不要把多个候选拼在一起",
        }

    template_bytes = await report_objects.read_template(template_object_key)

    with tempfile.TemporaryDirectory(prefix="yuxi-report-") as directory:
        out_path = os.path.join(directory, "filled.docx")
        try:
            receipt = await asyncio.to_thread(_fill_sync, template_bytes, mapping, data, out_path)
        except ReportUploadError as exc:
            return {"error": str(exc)}
        except Exception as exc:  # 模板原件损坏或引擎拒绝写入，都落成可读错误
            return {"error": f"填充失败：{exc}"}

        if not receipt.get("ok"):
            return {
                "error": "填充未通过校验，文档未生成",
                "details": receipt.get("errors") or receipt.get("warnings"),
            }

        with open(out_path, "rb") as handle:
            payload = handle.read()

    target = _safe_filename(filename or f"{found.name}_{found.slug}", found.slug)
    scope_path = f"/outputs/{target}"
    workdir = Workdir(workdir_relative_path, Workspace(str(uid)))
    await asyncio.to_thread(_write_artifact, workdir, scope_path, payload)

    return {
        "template_id": template_id,
        "path": f"{runtime_workdir_path(workdir_relative_path)}{scope_path}",
        "size_bytes": len(payload),
        "filled": receipt.get("filled", []),
        "skipped": receipt.get("skipped", []),
        "warnings": receipt.get("warnings", []),
        "unmatched_input": receipt.get("unmatched_input", {}),
        "hint": "文档已生成；如需展示给用户请用 present_artifacts 传入上面的 path",
    }
