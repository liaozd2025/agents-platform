"""产品事实真值表工具模块。

产品事实表（fact_layer_current 宽表）的只读查询工具。
产品确定性事实（规格/参数/数值类）的唯一权威来源，与向量检索链路相互独立。

本工具是独立注册的工具，不隶属知识库工具包，也不依赖会话挂载了哪个知识库；
与产品知识库的配合只发生在上层问答编排（事实表优先、检索兜底）。
"""

from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import text

from yuxi.infrastructure.observability.logging import logger
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.extensions.tools.registry import tool

# 产品知识库名称（仅用于上层问答编排的业务判断，如检索闸门；工具本身不依赖它）
PRODUCT_KB_NAME = "产品知识库"
# 事实表（宽表：一个产品一行，每个事实项一列）
_FACT_TABLE = "fact_layer_current"
# 宽表中的非事实项列
_NON_FACT_COLUMNS = ("product_id", "sources", "updated_at")


class QueryProductFactsInput(BaseModel):
    """查询产品事实输入模型"""

    product_name: str | None = Field(
        default=None,
        description="产品名称，支持部分匹配（如'阿司匹林'可命中'阿司匹林肠溶片'）",
    )
    fact_item: str | None = Field(
        default=None,
        description="要查询的具体事实项（如'有效期'、'用法用量'、'规格（说明书【规格】栏）'）。为空时返回该产品的全部事实",
    )
    query: str | None = Field(
        default=None,
        description="兼容别名：模型可能把产品名（可含事实项）放到 query 参数里传入，等价于 product_name",
    )


def _quote_ident(name: str) -> str:
    """把列名安全地包成带引号的 PostgreSQL 标识符"""
    return '"' + name.replace('"', '""') + '"'


async def _load_fact_columns(session) -> list[str]:
    """读取事实表的全部事实项列名（按建表顺序）"""
    result = await session.execute(
        text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :table_name "
            "ORDER BY ordinal_position"
        ),
        {"table_name": _FACT_TABLE},
    )
    return [row[0] for row in result if row[0] not in _NON_FACT_COLUMNS]


@tool(
    category="builtin",
    tags=["产品事实"],
    display_name="查询产品事实",
    args_schema=QueryProductFactsInput,
)
async def query_product_facts(
    product_name: str | None = None, fact_item: str | None = None, query: str | None = None
) -> Any:
    """查询产品事实表，获取产品确定性事实的权威当前值。

    事实表是产品事实数据的唯一权威来源，独立于知识库文档体系。
    当用户询问某个产品的确定性事实信息时，必须优先且只使用本工具查询，
    禁止改用检索知识库（query_kb）等向量检索工具。

    必须使用本工具的场景（有唯一正确答案的事实类问题）：
    - 产品的规格、成份、性状、用法用量
    - 产品的有效期、批准文号、贮藏条件、生产企业、上市许可持有人
    - 用户明确询问"某产品的某项指标是多少"

    不应使用本工具的场景：
    - 开放性、解释性、方法论类问题（如"为什么""怎么用"），改用检索知识库工具
    - 与产品事实数据无关的文档内容问题

    使用规则：
    1. 本工具返回的值即为当前权威答案，直接依据它组织回答，不要再用检索结果佐证或覆盖
    2. 若未查到对应产品或事实项，如实告知"事实表中暂无该项数据"，不要凭记忆编造数值
    3. product_name 传用户提到的产品名即可，支持部分匹配
    4. fact_item 传用户询问的事实项名称，为空时返回该产品的全部事实

    Args:
        product_name: 产品名称
        fact_item: 具体事实项，为空时返回该产品全部事实

    Returns:
        产品事实列表，每条包含事实项、当前值与来源信息
    """
    product_value = (product_name or "").strip()
    item = (fact_item or "").strip()
    alias_query = (query or "").strip()
    # 兼容模型传参走形：把产品名（可含事实项）写进 query 别名，如「乙酰半胱氨酸颗粒 有效期」
    if not product_value and alias_query:
        parts = alias_query.split()
        product_value = parts[0] if parts else ""
        if not item and len(parts) > 1:
            item = "".join(parts[1:]).strip()
    if not product_value:
        return "请提供要查询的产品名称"

    product_pattern = f"%{product_value}%"

    try:
        async with pg_manager.get_async_session_context() as session:
            fact_columns = await _load_fact_columns(session)
            if not fact_columns:
                return "产品事实表暂无数据"

            if item:
                exact = [c for c in fact_columns if c == item]
                fuzzy = [c for c in fact_columns if c != item and item in c]
                target_columns = exact or fuzzy
                if not target_columns:
                    return f"产品事实表中没有名为“{item}”的事实项。可用事实项：{'、'.join(fact_columns)}"
            else:
                target_columns = fact_columns

            select_list = ", ".join(_quote_ident(c) for c in target_columns)
            statement = text(
                f"""
                SELECT product_id, {select_list}, sources
                FROM {_FACT_TABLE}
                WHERE product_id ILIKE :product_pattern
                ORDER BY product_id
                LIMIT 20
                """
            )
            result = await session.execute(statement, {"product_pattern": product_pattern})
            rows = result.mappings().all()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"查询产品事实表失败: {exc}")
        return "产品事实查询失败，请稍后重试"

    if not rows:
        item_hint = f"事实项“{item}”" if item else "任何事实"
        return f"产品事实表中暂无“{product_name}”的{item_hint}数据"

    output = []
    for row in rows:
        sources = row.get("sources") or {}
        if item:
            for col in target_columns:
                value = row.get(col)
                if value is None:
                    continue
                source = sources.get(col) or {}
                output.append(
                    {
                        "产品": row["product_id"],
                        "事实项": col,
                        "当前值": value,
                        "来源文件": source.get("source_file"),
                        "来源等级": source.get("source_level"),
                        "生效日期": source.get("effective_date"),
                    }
                )
        else:
            facts = {}
            for col in fact_columns:
                if row.get(col) is not None:
                    facts[col] = row[col]
            source_files = sorted(
                {(meta or {}).get("source_file") for meta in sources.values() if (meta or {}).get("source_file")}
            )
            output.append(
                {
                    "产品": row["product_id"],
                    "事实": facts,
                    "来源文件": source_files,
                }
            )
    return output
