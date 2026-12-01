# Web 反馈接口

本页供 Web 产品集成和平台管理员查阅反馈采集的身份、请求与保留规则；不属于 Public API 协议。

## 反馈采集

反馈是 Web 产品功能，所有接口只接受产品 JWT，拒绝 API Key；Public API 不提供反馈路由。用户评价只接受自身产品会话的终态 Turn，且 `run_id` 必须等于该 Turn 的 `yuxi.result_run_id`，拥有明确的最终助手输出。等待、中间 Run 和无最终回答的错误返回 `409`，未知或越权目标返回 `404`。反馈直接提交 PostgreSQL，不创建 Input、Turn 或队列任务。

| 接口 | 输入与结果 |
| --- | --- |
| `PUT /api/agent/threads/{thread_id}/turns/{turn_id}/feedback` | 完整当前值 `{run_id, rating, reason}`；rating 为 `like` 或 `dislike`，reason 可省略或为 null，去除首尾空白后最多 2000 字符；提交后返回记录 ID 和持久值 |
| `DELETE /api/agent/threads/{thread_id}/turns/{turn_id}/feedback?run_id=…` | 撤销当前用户评价，合法目标重复撤销返回 `204`；Agent 标记保持保留 |
| `GET /api/agent/threads/{thread_id}/feedback` | 自身会话的记录，source 可为 `user` 或 `agent`；重复参数 run_ids 最多 100 个；limit 为 1–100，after 使用上一页 last_id |

反馈列表返回 `{items, has_more, last_id}`。每条记录包含来源、评价或原因、UTC 时间、Agent、Session/Turn/Run 标识和 Run 当前状态。游标必须属于相同身份与过滤条件，否则返回 `400`。每个 Run 保留一份当前用户评价，重复完整状态写入不增行；多个客户端并发修改采用最后提交值，不保留点击历史。归档保留记录，删除会话后查询隐藏记录。

`GET /api/system/agent-feedback` 和 `GET /api/system/agent-feedback/agents` 要求产品 JWT 具备 `dashboard:view`。列表按 agent_id、source、rating 筛选并分页。筛选项来自实际反馈记录，包括已经删除的智能体。缺少权限的用户和 API Key 均返回 `403`。

反馈详情的「打开 Langfuse Trace」使用相同的 `dashboard:view` 权限，通过 `GET /api/system/agent-feedback/{feedback_id}/langfuse` 从反馈的 Run 找到所属 Turn。原会话已删除时返回 `404`。自身会话调试入口 `GET /api/agent/threads/{thread_id}/turns/{turn_id}/langfuse` 要求超级管理员产品 JWT，并核对会话拥有者与 Turn 归属。两者返回 `{turn_id, langfuse_trace_id, langfuse_url}`。缺少本轮 Trace 时后两个字段为 null，配置或 URL 解析不可用时 URL 为 null。[接入 Langfuse](./langfuse-integration.md)

Agent 可通过[改进标记工具](../agents/tools-system.md#内置工具-记录改进线索)记录流程纠正或经验候选。保存反馈只完成采集，后续复盘和 Skill 更新需要独立流程。
