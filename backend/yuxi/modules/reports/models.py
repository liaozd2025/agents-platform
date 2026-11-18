"""报表模板的持久化映射。

模板是「记录」，不是文件：一行代表一个模板版本，docx 原件存在对象存储里，
由 ``object_key`` 指过去。字段映射与待审候选都是 JSONB，跟随记录一起
原子更新，不存在"映射文件写成功、索引没更新"的中间态。
"""

from typing import Any

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from yuxi.infrastructure.postgres.base import JSON_VALUE
from yuxi.infrastructure.postgres.base import BusinessBase as Base
from yuxi.shared.datetime import format_utc_datetime, utc_now

# 模板状态：pending(已登记待解析) → parsing(解析中) → review(待人工审核) → ready(可用) / failed
REPORT_TEMPLATE_STATUSES = ("pending", "parsing", "review", "ready", "failed")


class ReportTemplate(Base):
    """一个报表模板版本：元数据、原件位置、字段映射与审核状态。"""

    __tablename__ = "report_templates"
    __table_args__ = (
        UniqueConstraint("slug", "version", name="uq_report_templates_slug_version"),
        Index("ix_report_templates_sha256", "template_sha256"),
        Index("ix_report_templates_current", "slug", "is_current"),
    )

    id = Column(String(64), primary_key=True, comment="模板记录 ID")
    slug = Column(String(128), nullable=False, index=True, comment="模板稳定标识；同名模板升版复用")
    version = Column(Integer, nullable=False, default=1, comment="版本号，从 1 递增")
    is_current = Column(Boolean, nullable=False, default=True, comment="是否为该 slug 的当前版本")
    name = Column(String(200), nullable=False, comment="展示名称")
    hospital = Column(String(200), nullable=True, comment="适用医院/机构")
    description = Column(Text, nullable=True, comment="用途说明")
    source_filename = Column(String(512), nullable=False, comment="上传时的原始文件名，仅作溯源")
    template_sha256 = Column(String(64), nullable=False, comment="原件内容哈希，同时决定对象地址")
    object_key = Column(String(512), nullable=False, comment="对象存储中的原件 key")
    size_bytes = Column(Integer, nullable=False, default=0, comment="原件字节数")
    mapping = Column(JSON_VALUE, nullable=False, default=dict, comment="字段映射（引擎 mapping 结构）")
    candidates = Column(JSON_VALUE, nullable=False, default=list, comment="待人工审核的候选锚点")
    fingerprint = Column(JSON_VALUE, nullable=True, comment="结构指纹，用于判断映射能否沿用")
    field_dict_version = Column(String(32), nullable=True, comment="注册时所用字段字典的版本指纹")
    status = Column(String(16), nullable=False, default="pending", index=True, comment="模板状态")
    error = Column(Text, nullable=True, comment="最近一次失败原因")
    field_count = Column(Integer, nullable=False, default=0, comment="已绑定字段数")
    filled_slots = Column(Integer, nullable=False, default=0, comment="可写入位置数")
    coverage = Column(Float, nullable=True, comment="候选被采用的比例")
    review_count = Column(Integer, nullable=False, default=0, comment="待人工确认条数")
    created_by = Column(String(128), nullable=True, comment="上传者用户名")
    created_at = Column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)

    def to_summary(self) -> dict[str, Any]:
        """列表页需要的摘要；不返回 mapping 与候选正文。"""
        return {
            "id": self.id,
            "slug": self.slug,
            "version": self.version,
            "is_current": bool(self.is_current),
            "name": self.name,
            "hospital": self.hospital,
            "description": self.description,
            "source_filename": self.source_filename,
            "template_sha256": self.template_sha256,
            "size_bytes": self.size_bytes,
            "status": self.status,
            "error": self.error,
            "field_count": self.field_count,
            "filled_slots": self.filled_slots,
            "coverage": self.coverage,
            "review_count": self.review_count,
            "field_dict_version": self.field_dict_version,
            "created_by": self.created_by,
            "created_at": format_utc_datetime(self.created_at),
            "updated_at": format_utc_datetime(self.updated_at),
        }

    def to_detail(self) -> dict[str, Any]:
        """详情/工具调用需要的完整视图，含字段清单与待审候选。"""
        return {
            **self.to_summary(),
            "object_key": self.object_key,
            "mapping": self.mapping or {},
            "candidates": self.candidates or [],
            "fingerprint": self.fingerprint or {},
            "fields": (self.mapping or {}).get("fields", []),
        }
