# 报表模板库：模板作为一等记录而非附件

状态：implemented
类型：feature
Owner：backend/yuxi/modules/reports/services/templates.py

## 问题

入院申请报告目前只有 SOP：Agent 每轮都要重新扫描用户上传的模板、自己推断字段位置，同一份模板反复解析，且写回路径跑不通（沙盒镜像没有 python-docx 与 lxml，`SANDBOX_CONTAINER_NETWORK=none` 无法安装）。已有的 `docx_filler` 引擎能可靠完成「模板 + 字段映射 → 填充文档」，但它的数据落在本地目录（`templates/<tid>.docx` + `mappings/<tid>.json`），按模板名寻址，升版会覆盖同名文件；而 mapping 里记录的 `source.sha256` 在填充时并不校验，只比对表数/行列/格数的结构指纹。文字改动不改结构，旧映射套新模板仍能通过校验，字段错位是静默的。

## 决策

### 实现方案

模板是持久实体，一行记录 = 一个模板版本：

- **`report_templates`（business schema 12）** 持有元数据、`mapping`（JSONB）、`candidates`（JSONB，待审候选）、结构指纹、状态与规模指标。`(slug, version)` 唯一；同 slug 只有一行 `is_current`。
- **MinIO 私有桶 `report-templates`** 存原件，key 由内容决定：`templates/{sha256[:2]}/{sha256}.docx`。写入前 `astat_file` 判存在，重复内容不产生第二份字节。不同 slug 可以引用同一个 key。
- **引擎**（`modules/reports/engine/`）从 `docx_filler` 收敛移植 4063 行，只去掉了 `.doc` 转换依赖：`convert.py` 变成准入守卫，非 OOXML 包显式失败。字段字典随代码走，记录里只存它的内容指纹。
- **解析**：`parse_and_finalize` 是唯一入口。同步上传在请求内 `asyncio.to_thread` 执行后落库；批量上传只登记记录与原件，由 ARQ `process_report_template_parse` 逐份推进。两条路径共用同一状态机（`pending → parsing → review → ready/failed`），不做分支逻辑。
- **审核**：`apply_review` 用同一份原件重新抽取候选后按决策重算映射，`idx` 越界显式失败；已确认条目在 `candidates` 上打 `reviewed`，分批审核不会让待审数回退。
- **准入**：解析前校验文件字节数（≤20MB）、zip 条目数（≤2000）、解压总量（≤200MB）、压缩比（≤100:1）。同步路径的线程超时无法终止正在解压的线程，所以防线放在解析之前。

失败边界：单份模板解析失败只把该行置 `failed` 并记 `error`，不回滚同批其它记录；删除记录后若没有任何行再引用该 `object_key` 才回收对象，回收失败只记日志不回滚业务结果。

## 替代方案

- **把 mapping 存进 MinIO 或文件系统**：无法按字段反查、无法在同一事务内同时更新映射与状态、也无法做版本 diff；拒绝。
- **沿用 `templates/<name>.docx` 按名寻址**：升版覆盖不可察觉，正是本次要消除的静默错位来源；拒绝。
- **解析全部走异步**：单份模板解析实测 20ms 级，转异步会让上传者拿不到即时结果，且要额外维护轮询；拒绝。
- **解析全部走同步**：批量 100 份会长时间占用 API 进程，且畸形文件在 API 内的放大效应最大；拒绝。
- **v1 不做人工审核**：低于阈值的候选只能全收或全丢，两者都会静默产生错误模板；拒绝。

## 后果

- 模板升版不可能覆盖旧原件：地址由内容决定，旧映射永久指向它注册时的那份字节。
- 同一份 docx 可以注册成多个业务模板（不同 slug、不同字段口径），共享一份对象；删除其中一条不会误删原件。
- `report_templates` 之外没有第二处模板清单，`mappings/index.json` 这类派生索引不再存在。
- business schema 从 11 升到 12。已有数据的库不能走 app-init 的 fresh baseline，需执行 `scripts/schema/upgrade_business_12_report_templates.sql` 后由版本表记录目标版本。
- 原件对象名不可读，展示名以 base64 写入对象元数据（S3 元数据只接受 US-ASCII）。
- 本轮不含权限：路由只要求登录用户，模板全局共享；`created_by` 仅作数据保留。

## 验证

- 引擎在 API 容器内实测解析真实模板：22ms、24 候选、22 字段、覆盖率 1.0，`by_policy` = `{auto:16, review:8}`。
- 端到端（真 PostgreSQL + 真 MinIO）：上传 → `status=review`、`review_count=8`、`candidates=24` → 提交 8 条决策 → `status=ready`、`review_count=0` → 填充 `ok=True`、`fingerprint_match=True`、产物 13364 字节。
- 幂等与去重：同 slug 同内容重复上传返回同一 `id` 且状态不变；不同 slug 同内容新建记录但复用同一 `object_key`。
- 批量：zip 内 3 个条目（含一个坏文件）→ 幂等命中的不计入新建、坏文件进 `rejected`、新建记录由 worker 推进到 `ready`。
- HTTP（TestClient，注入登录依赖）：`GET /api/report-templates` 200、`POST` 201、`POST /{id}/review` 200、`GET /{id}/download` 200（14645 字节，与上传一致）、`DELETE` 204。
- 未执行：`scripts/ci/verify_engineering_contracts.py`、前端 lint/unit 与浏览器验证（前端尚未实现）。

## 补充：Agent 工具与模板库页面

**问题**：模板库建好后，智能体仍按老办法让用户每次上传表格、用 python-docx 在沙盒里逐格写回；同一份表单每个会话都要重新定位落点，错位无法复现也无法追责。

**决定**：
- 新增三个内置工具，走 `admission-form-fill` 的 `tool_dependencies` 门控，不常驻装配：
  - `list_report_templates`：列当前版本模板，返回 `fillable`（`status == ready`）。
  - `get_report_template`：按 ID / slug / 名称定位，返回已绑定字段（key、中文名、类型、必填、可选项）；定位不唯一时返回候选让模型确认，不猜。
  - `fill_report_template`：只接受 `ready` 模板，取 MinIO 原件 → 引擎填充（`strict=True` 指纹校验）→ 原子写入 `<workdir>/outputs/`，回执给出写入、跳过、告警与未识别输入。
- `GET /api/report-templates/{id}` 额外返回标准字段字典，供审核页把候选改成 field_key；字典仍只由代码持有，不入库。
- 前端在「智能体扩展」增加「报表模板」页签：列表、上传（单份同步 / zip 批量）、详情抽屉（字段清单 + 待审候选逐条采用/改字段）、下载、重新解析、删除。

**替代方案**：
- **把工具加进 `BASE_TOOL_NAMES` 常驻**：所有会话都挂报表工具，与「只有填报场景才需要」不符；拒绝。
- **让工具直接返回 docx 字节给模型**：模型无法落地文件，且会把二进制塞进上下文；拒绝。
- **保留沙盒手工写回为主路径**：落点不再由审核结果决定，模板升版就会静默错位；Skill 里改为「模板库优先，无可用模板才手工填写」。

**后果**：模板库路径下产物路径固定为 `<workdir>/outputs/<模板名>.docx`；同名字段重复填充会覆盖上一份产物，需要保留历史时由用户改文件名。权限仍未接入，页签对所有登录用户可见。


## 补充：模板列表页与报表工作台对齐

**问题**：模板库列表只有「字段数 + 待审数」，看不出解析到底发生了什么——禁区有几个、有没有判据没命中的陌生形态、量化评分表被登记成几行、必填字段是否缺位。原报表工作台（`docx_filler/web`）已把这些做成一列类型徽章，平台侧没有理由退化成一句「N 个字段」。

**决定**：
- 列表列改为 模板 / 字段 / 覆盖率 / 类型 / 状态 / 注册时间 / 操作，与原工作台一致。
- 类型徽章四类，全部来自引擎 `mapping.stats`，前端不重算：
  - `禁区 N`（`non_fillable`，红）：签字/审批/盖章、模板已预勾、版面结构文字，类型上不可写；
  - `未识别 N`（`by_slot.unknown`，琥珀）：判据没命中的形态，用来暴露缺口而不是静默少提；
  - `评分矩阵 N 区/M 行`（`regions` / `matrix_rows`，灰）：量化表逐行登记，不淹没字段；
  - `不可见机制 N 类`（`forms`，灰）：窗体域/内容控件/域代码等文本层看不见的位置。
- 状态列用「就绪 / 待审 N / 解析失败」加 `缺必填 N`（`required_missing`）两个徽章，替代原来的纯状态 tag。
- 服务端在列表与详情响应里带 `type_stats`，并在服务端把 slot id 翻成中文名（`engine.slot_label`）；前端不再自带一份切片枚举。

**替代方案**：
- **前端自己解析 `mapping`**：列表接口要返回整份映射（含全部候选），响应体放大十几倍，且类型名枚举会被复制到前端；拒绝。
- **每条记录再拉一次详情**：列表 20 行就是 20 个请求；拒绝。

**后果**：`GET /api/report-templates` 与 `GET /api/report-templates/{id}` 多返回 `type_stats`；未解析完的记录（pending/failed）返回全零，列表不因此分支。行内主操作是「详情」而不是原工作台的「填表」——平台里的填表由智能体在会话内调用 `fill_report_template` 完成，页面不重复实现一套手工填表表单。

## 补充：产品消歧在模板库路径上不能省

**问题**：15:35 那次填表（代温灸膏）没有做 Gate 2 消歧就写了。事实表返回 1 条产品记录、1 个厂家，但规格栏并列 4 种包装（8/12/16/40 贴）；用户口述的"5贴"与四种都对不上。模型把四条并列规格拼成一串传给 `spec`，引擎按 `max_len=60` 硬切，回执仍报成功、只留一条 `超长截断` 告警，文档里是半截规格。

两层原因：
- **SOP 自身**：Phase 1 的模板库快捷分支写"命中且 fillable → 直接进入 Phase 2 取证"，字面跳过了 Phase 0 的 Gate 1/Gate 2。模板库只该省掉模板扫描，不该省消歧。
- **工具无拦截**：`fill_report_template` 只做类型与长度处理，"一个字段塞多个候选"不构成失败，所以链路上没有任何一处会停下来。

**决定**：
- SKILL.md 快捷分支改为"先回 Phase 0 过 Gate 1/Gate 2，再取字段清单进 Phase 2"；Gate 2 判据从"多条产品记录"改为"任一字段出现并列候选值"，并明示同一单元格内并列多个包装规格同样算歧义、用户口述规格对不上时必须提问。
- 工具层加 `reports/values.parallel_candidates`：值超过字段 `max_len`、且按「、，；;换行」拆出 ≥2 段、每段含数字且不超过 40 字时，判定为并列候选，拒绝生成文档并回传候选列表，由模型向用户确认。上限内不判定——引擎不会截断，不构成静默损坏。

**替代方案**：
- **工具自己查事实表比对**：工具不知道本次产品来自哪次查询，多查一次会把数据源顺序（事实表 → 知识库 → 用户材料）搬进工具层，拒绝。
- **引擎超限直接抛错**：会改变字段字典的既有语义，长字段（`import_reason` 800 字）也会受影响，超出本次缺陷范围，拒绝。

**后果**：并列多候选的规格/剂型会被挡在写盘前，模型必须先问用户；单一值超上限仍是截断 + 告警（未改）。判定依赖数字与分隔符形态，纯并列文字（如"甲医院、乙医院"）不会被拦。
