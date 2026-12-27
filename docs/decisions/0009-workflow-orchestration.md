# ADR-0009：工作流与拖拽编排（阶段 2/3，2026-12-25 批准）

- 状态：已批准，进入实现
- 提案：`docs/specs/workflow-orchestration-proposal.md`
- 业主确认：采用“每步普通 task + 控制面 DAG 调度”的最小实现；步骤间只传 `result_ref`/摘要；首批真实验收用 `nodeb-main → nodea-main → liusheng-main`；并发 run 上限 4、每节点 1。

## 决策

1. 工作流定义（Workflow）与运行（WorkflowRun）由上海云控制面持久化；AgentCard 注册表仍只有一份。
2. 每个 step 仍创建普通 task（dedicated/generic），复用既有状态机、lease/fencing、checkpoint、result_ref 与审计；task 数据新增可选 `workflow` 字段（run_id/step_id/attempt）。
3. 调度语义：串行、并行 fan-out、all/any 汇合、失败重试（默认 0，最多 3）、取消、run 级超时；专属步骤不得跨节点迁移。
4. 审计新增 workflow.* 事件；step 的 task 仍产生既有 task.* 审计链。
5. 官网拖拽画布只消费控制面 API，产出 workflow spec，不直接调用节点、不另建注册表。
6. 权限沿用现有角色：读 viewer，创建/运行/取消 dispatcher；步骤 permission_scope 沿用现有权限目录。

## 实施阶段

- 阶段 B：控制面工作流存储/调度器/API/审计 + 单元测试（embro）。
- 阶段 C：官网拖拽画布 + run 视图 + 浏览器 E2E（embro）。
- 阶段 D：三节点真实串行/并行闭环验收 + 证据归档 + AI Notes。

## 边界

- 不引入 Conductor/Hatchet 作为当前实现；保留为未来可选执行后端。
- 不承诺 exactly-once；步骤幂等键 `wf:<run_id>:<step_id>:<attempt>`。
- 步骤输入模板只允许 `run.input.*`、`steps.<id>.result_ref`、`steps.<id>.summary`。

## 补充（2026-12-25，工作流库与运行历史回看）

1. 新增只读列表接口 `GET /v1/workflow-runs?workflow_id=<id>&limit=<1..200>`（viewer 及以上）：按创建时间倒序返回 run 摘要（`run_id`/`workflow_id`/`workflow_version`/`state`/`error`/时间戳 + 每步 `step_id`/`state`/`attempt`/`task_id`），不含 run input、prompt、result_ref 与 summary 正文。
2. 官网“工作流”tab 增加可折叠「工作流库」：列出已保存工作流（名称、workflow_id 短码、创建时间、步骤数），点「打开」按依赖拓扑分层还原到画布并继续编辑；顶部 badge 显示当前已打开 workflow_id。
3. 打开/保存工作流后从后端加载该工作流历次 run（chips + 点击复用详情时间线，活动 run 继续 3 秒轮询）；数据不落 localStorage/sessionStorage，刷新页面后仍可回看。
4. 后端仍无 PUT/PATCH 更新工作流接口：保存总是创建新 workflow_id；画布改动后提示另存为新工作流。
5. 契约（`docs/api/openapi.yaml`）补齐 Workflows 相关路径与 schema；`GET /v1/workflow-runs` 与 `GET /v1/workflow-runs/{run_id}` 路由不冲突。
