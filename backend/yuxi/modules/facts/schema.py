"""产品事实表（Fact Layer）建表基线。

事实表是独立的 PostgreSQL 宽表（一个产品一行，每个事实项一列），
与知识库基线版本解耦：它不属于 business/knowledge schema 基线的一部分，
由 app-init 幂等补建，因此不改变既有 schema 版本号。
"""

from sqlalchemy import text

FACT_TABLE = "fact_layer_current"

# 宽表中的非事实项列
NON_FACT_COLUMNS = ("product_id", "sources", "updated_at")

# 事实项列（按展示顺序；新增事实项时需要同时改这里）
FACT_COLUMNS = (
    "药品名称（通用名）",
    "用法用量",
    "不良反应",
    "性状",
    "成份",
    "注意事项",
    "禁忌",
    "药品名称（汉语拼音）",
    "适应症（功能主治）",
    "规格（说明书【规格】栏）",
    "药物相互作用",
    "包装",
    "有效期",
    "生产企业",
    "药理毒理",
    "药品名称（英文名）",
    "贮藏",
    "执行标准",
    "儿童用药",
    "孕妇及哺乳期妇女用药",
    "批准文号",
    "老年用药",
    "药物过量",
    "药代动力学",
    "上市许可持有人",
    "药品类别",
)

_CREATE_FACT_TABLE = f"""
CREATE TABLE IF NOT EXISTS {FACT_TABLE} (
    product_id text PRIMARY KEY,
    {", ".join(f'"{column}" text' for column in FACT_COLUMNS)},
    sources jsonb,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
)
"""


async def ensure_fact_tables(session) -> None:
    """幂等创建事实表；已存在时只补齐缺失的事实项列。"""
    await session.execute(text(_CREATE_FACT_TABLE))
    result = await session.execute(
        text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :table_name"
        ),
        {"table_name": FACT_TABLE},
    )
    existing = {row[0] for row in result}
    for column in FACT_COLUMNS:
        if column in existing:
            continue
        quoted = '"' + column.replace('"', '""') + '"'
        await session.execute(text(f"ALTER TABLE {FACT_TABLE} ADD COLUMN {quoted} text"))
