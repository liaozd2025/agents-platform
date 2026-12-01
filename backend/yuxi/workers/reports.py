"""报表模板的后台解析任务。

批量上传只登记记录与原件，解析在 worker 里逐份推进；每份模板独立提交，
单份失败不会回滚同批其它模板。
"""

from __future__ import annotations

from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.reports.repositories import templates as repo
from yuxi.modules.reports.services.parsing import parse_and_finalize

# 单批最多 100 份模板，每份解析在秒级；留足余量覆盖慢盘与人工排队。
REPORT_TEMPLATE_PARSE_TIMEOUT_SECONDS = 30 * 60


async def process_report_template_parse(ctx: dict, template_ids: list[str]) -> dict[str, int]:
    """依次解析待处理的模板记录，返回各状态的完成数量。"""
    counts = {"ready": 0, "review": 0, "failed": 0, "skipped": 0}
    for template_id in template_ids or []:
        try:
            async with pg_manager.get_async_session_context() as session:
                template = await repo.get(session, template_id)
                if template is None or template.status not in ("pending", "failed"):
                    counts["skipped"] += 1
                    continue
                template = await parse_and_finalize(session, template)
                status = template.status
        except Exception as exc:  # 单份模板的异常不能中断整批
            logger.warning("报表模板后台解析异常 template_id={}: {}", template_id, exc)
            status = "failed"
        counts[status] = counts.get(status, 0) + 1
    return counts
