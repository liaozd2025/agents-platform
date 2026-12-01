-- 业务域 schema 11 -> 12：新增报表模板库。
--
-- 适用场景：库中已有业务数据（知识库、会话、事实表等），不能走 app-init 的
-- fresh baseline 重建路径。执行前先停机备份，脚本在事务内记录目标版本。
--
-- 用法：
--   docker compose exec -T postgres psql -U postgres -d yuxi \
--     -v ON_ERROR_STOP=1 -f - < scripts/schema/upgrade_business_12_report_templates.sql
--
-- 幂等：建表与索引都带 IF NOT EXISTS，重复执行不会报错也不会丢数据。

BEGIN;
SELECT pg_advisory_xact_lock(hashtextextended('yuxi:schema-migration', 0));

DO $$
BEGIN
    IF (SELECT version FROM yuxi_schema_migrations WHERE domain = 'knowledge') IS DISTINCT FROM 4
        OR NOT EXISTS (SELECT 1 FROM yuxi_schema_migrations WHERE domain = 'business' AND version IN (11, 12))
        OR EXISTS (SELECT 1 FROM yuxi_schema_migrations WHERE domain = 'initializing') THEN
        RAISE EXCEPTION '需要已完成初始化的企业 business 11/12、knowledge 4';
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS report_templates (
    id VARCHAR(64) NOT NULL,
    slug VARCHAR(128) NOT NULL,
    version INTEGER NOT NULL,
    is_current BOOLEAN NOT NULL,
    name VARCHAR(200) NOT NULL,
    hospital VARCHAR(200),
    description TEXT,
    source_filename VARCHAR(512) NOT NULL,
    template_sha256 VARCHAR(64) NOT NULL,
    object_key VARCHAR(512) NOT NULL,
    size_bytes INTEGER NOT NULL,
    mapping JSONB NOT NULL,
    candidates JSONB NOT NULL,
    fingerprint JSONB,
    field_dict_version VARCHAR(32),
    status VARCHAR(16) NOT NULL,
    error TEXT,
    field_count INTEGER NOT NULL,
    filled_slots INTEGER NOT NULL,
    coverage FLOAT,
    review_count INTEGER NOT NULL,
    created_by VARCHAR(128),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_report_templates_slug_version UNIQUE (slug, version)
);

CREATE INDEX IF NOT EXISTS ix_report_templates_slug ON report_templates (slug);
CREATE INDEX IF NOT EXISTS ix_report_templates_status ON report_templates (status);
CREATE INDEX IF NOT EXISTS ix_report_templates_sha256 ON report_templates (template_sha256);
CREATE INDEX IF NOT EXISTS ix_report_templates_current ON report_templates (slug, is_current);

UPDATE yuxi_schema_migrations
SET version = 12, applied_at = CURRENT_TIMESTAMP
WHERE domain = 'business' AND version = 11;
COMMIT;

-- 回读：应输出 business|12
SELECT domain, version FROM yuxi_schema_migrations WHERE domain = 'business';
