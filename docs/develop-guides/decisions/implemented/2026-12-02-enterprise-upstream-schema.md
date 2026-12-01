# 企业库合入上游 0.8.1.beta2 的迁移顺序

状态：implemented
类型：architecture
Owner：backend/yuxi/migrations/main.py

## 问题

上游 business 9、knowledge 2 与企业 business 12、knowledge 4 分别演进。企业库保存角色分配、组织历史、模板原件索引和产品事实。直接沿用任一版本号，会让缺表或缺列的旧库通过检查。

## 决策

### 实现方案

合并基线为 business 17、knowledge 4。空库由 app-init 注册 ORM 并建表，再补齐独立事实表和内置角色。已有企业库停机、备份数据库及 Skill 目录、排空运行和待处理输入后，按下表执行。所有 Python 入口均在后端环境运行。

| 来源 | 迁移入口 | 结果 |
|---|---|---|
| 11/4 | `scripts/schema/upgrade_business_12_report_templates.sql` | 12/4，建立报表模板表 |
| 12/4 | `python -m yuxi.migrations.agent_plugins export <目录>`，审阅 plan 和部署的插件声明后执行同模块的 `apply <目录>` | 13/4，转换旧 Skill 依赖，登记内置 MCP 所有权，添加个人凭据请求头列 |
| 13/4 | `python -m yuxi.migrations.agent_state_view` | 14/4，会话终态投影 |
| 14/4 | `python -m yuxi.migrations.workspace_recent_files` | 15/4，最近打开文件 |
| 15/4 | `python -m yuxi.migrations.workspace_usage` | 16/4，工作区用量快照 |
| 16/4 | `python -m yuxi.migrations.scheduled_task_targets` | 17/4，定时任务目标、单次计划及派发恢复 |

运行 app-init 同步内置内容。产品事实工具走基础工具注册，报表工具随入院申请表插件激活。知识检索继续由知识库插件单独授权。API 与 worker 启动时核对两个版本，发现不匹配即退出。

## 替代方案

直接把企业版本调回 9/2 会混淆两个权限模型。运行时统一执行 create_all 也无法转换已有 Skill 配置、定时任务状态或现有列约束。

## 后果

旧企业部署需要一次离线升级。原生上游 9/2 缺少企业身份与组织事实，不能仅通过修改版本行加入企业部署。迁移保留上游已有离线步骤各自的起止版本。

## 验证

在隔离 PostgreSQL 上分别执行空库初始化和企业 12/4 升级。升级前使用 `c83dbcb0a` 建库并写入测试产品，升级后回读该记录，并比对两库的列类型、可空性、默认值、索引和约束。运行 `test/integration/services/test_schema_migration_version.py` 覆盖错误版本拒绝、并发锁、重跑和定时任务回填。
