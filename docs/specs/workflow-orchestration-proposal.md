# 工作流与拖拽编排规格提案（阶段 2/3 候选，未冻结）

- 日期：2026-12-25
- 状态：已批准（D-12，2026-12-25；见 ADR-0009）
- 范围：上海云控制面工作流编排、官网拖拽画布、节点适配器执行；不改变节点独立 Gateway、智能体、记忆、技能、工作区与凭据边界。
- 关联：`docs/specs/SPEC.md` 第 6 节（Task）、ADR-0002/0007/0008。

## 1. 背景与目标

当前 SPEC 只定义单任务模型：一个任务 → 一个节点/智能体（dedicated 或 generic）。业主提出要支持多智能体串联/并行编排，并通过官网拖拽智能体、连线编排任务。本提案定义最小可验收的工作流闭环：

1. 在官网画布把各节点的智能体拖入画布、用连线定义依赖与数据流，保存为工作流定义并运行。
2. 控制面按 DAG 调度：串行、并行 fan-out、汇合 fan-in、失败重试与取消。
3. 每个步骤仍是现有任务账本里的独立 task，复用 claim/lease/fencing/checkpoint/result_ref/审计，不另建执行通道或注册表。
4. 全流程可观测：workflow run → step → task → 审计链可回放。

## 2. 非目标

- 不把工作流引擎做成新的注册表；AgentCard 仍只有上海云一份。
- 不允许步骤读取其他节点的本地记忆或凭据；步骤间只传递受控结果引用/摘要。
- 不承诺 exactly-once；沿用 at-least-once + 幂等键。
- 专属（dedicated）步骤不得静默跨节点迁移。
- 不在本提案冻结生产工作流引擎选型（Conductor OSS / Hatchet 仍为候选）。

## 3. 数据模型

### 3.1 Workflow（定义，版本化）

```json
{
  "workflow_id": "wf-...",
  "version": 1,
  "name": "客户问题分诊与回复",
  "steps": [
    {"step_id": "s1", "name": "分诊", "target": {"node_id": "...", "agent_id": "nodeb-main"}, "mode": "dedicated",
     "input": {"prompt": "对以下问题分类：{{run.input.text}}"},
     "acceptance": ["返回分类标签"], "budget": {"time_limit_seconds": 120},
     "permission_scope": ["tasks.create", "tasks.read"],
     "depends_on": [], "join": "all", "on_failure": "fail"},
    {"step_id": "s2", "name": "ERP 查询", "target": {"node_id": "...", "agent_id": "nodea-zxerp_v2"}, "mode": "dedicated",
     "input": {"prompt": "按分类查询：{{steps.s1.result_ref}}"}, "depends_on": ["s1"], ...},
    {"step_id": "s3", "name": "汇总回复", "target": {"node_id": "...", "agent_id": "liusheng-main"}, "mode": "dedicated",
     "input": {"prompt": "汇总：{{steps.s1.result_ref}} {{steps.s2.result_ref}}"}, "depends_on": ["s2"], ...}
  ],
  "run_input_schema": {"text": "string"}
}
```

- `depends_on` 构成 DAG；禁止环与自依赖。
- `join`: `all`（默认，全部前驱成功才就绪）或 `any`（任一成功）。
- `on_failure`: `fail`（默认，整条 run 失败）或 `continue`（标记该分支失败，后续 all-join 不执行）。
- 模板变量只允许 `run.input.*` 与 `steps.<id>.result_ref` / `steps.<id>.summary`；不得引用节点本地路径、token 或会话正文。
- 步骤预算不得大于 run 预算；每步 permission_scope 独立校验。

### 3.2 WorkflowRun

- `run_id`、`workflow_id`、`workflow_version`、`state`、`input`、`created_at`、`updated_at`、`steps` 状态表。
- 状态：`pending → running → succeeded / failed / cancelled`。
- 幂等键：调用方身份 + `idempotency_key`；重复请求返回原 run。

### 3.3 Step 与 Task 的映射

- 每个 step 被调度时创建一条普通 task：
  - `mode`: 沿用 step 的 `dedicated`/`generic`；dedicated 必须带 `node_id`+`agent_id`。
  - `idempotency_key`: `wf:<run_id>:<step_id>:<attempt>`（attempt 从 1 递增）。
  - `input`: 由模板展开后的 prompt + 只读引用。
  - 任务账本新增可选 `workflow` 字段：`{"run_id","step_id","attempt"}`，其余状态机、fencing、checkpoint、result_ref 不变。
- step 状态由 task 状态驱动：task `done` → step `succeeded`；`failed` → 按 `on_failure` 重试或失败；`cancelled` → step `cancelled`。
- 不新增执行通道；节点适配器仍只 claim 普通任务。

## 4. 调度语义

1. run 创建后，所有入度为 0 的 step 进入 `ready`，控制面为每个就绪 step 创建 task（受 run 并发上限约束，默认 4，可配置）。
2. step 的 task 终态后，控制面推进 DAG：满足 `join` 条件的前驱全部成功 → 后继 `ready`；否则按 `on_failure` 处理。
3. 并行：同一层多个 step 各自创建 task，可分布到不同节点/智能体；专属步骤仍固定目标。
4. 汇合：`all` 等待所有前驱成功；`any` 任一成功即继续（其余分支可继续或取消，按策略）。
5. 失败重试：`max_retries`（默认 0，可配 0..3）与 `retry_backoff_seconds`；重试创建新 task（新 idempotency key attempt）并保留审计链。
6. 取消：`POST /v1/workflow-runs/{id}/cancel` 将 run 置 `cancelling`，对其活动 task 调用现有取消通道；节点确认后 step/run 进入 `cancelled`；无法确认时保持 `cancelling` 并告警，不伪造。
7. 并发与限流：每节点默认最多 1 个并行 step（可配置）；超限的 ready step 保持 `ready` 等待，不丢任务。
8. 超时：run 级 `time_limit_seconds` 必填；到期后取消活动 task 并将 run 置 `failed`（带 `run_timeout` 错误码）。

## 5. 审计与可观测性

- 新增审计事件（只含 id/状态/时间，不含输入正文与凭据）：
  - `workflow.created`、`workflow.updated`、`workflow_run.started`、`workflow_step.ready`、`workflow_step.task_created`、`workflow_step.succeeded`、`workflow_step.failed`、`workflow_run.succeeded`、`workflow_run.failed`、`workflow_run.cancelled`。
- 每个 step 的 task 仍产生既有 `task.created → claimed → running → checkpointed → done` 审计；run 详情可按 sequence 回放。
- 官网工作流视图只读控制面 API，不缓存为第二数据源。

## 6. API 草案

- `POST /v1/workflows`（创建/校验 DAG；环、缺字段、未知权限、越界预算 → 400）
- `GET /v1/workflows/{id}`、`GET /v1/workflows`
- `POST /v1/workflows/{id}/runs`（创建 run，返回 run_id；幂等）
- `GET /v1/workflow-runs/{id}`（run + steps + 关联 task_id/result_ref）
- `POST /v1/workflow-runs/{id}/cancel`
- 权限：`workflows.read` / `workflows.write` / `workflow-runs.create`；沿用控制面角色。

## 7. 官网拖拽画布（仅消费控制面）

- 画布左侧为注册表里的节点/智能体列表（来自 `/v1/agents`，按节点分组）；拖拽智能体到画布生成 step 节点。
- 连线定义依赖：从一个 step 输出拖到另一个 step 输入；UI 阻止环并实时校验。
- 右侧属性面板：步骤名称、输入模板、验收、预算、权限、重试、join 策略。
- 顶部：保存草稿、校验、运行、查看 run 时间线；运行态在 3D 地图上高亮涉及的节点与链路。
- 画布只产出 workflow spec 并调用控制面 API；不直接调用节点，不新建注册表。

## 8. 验收门禁（建议 AT-WF）

1. 创建含环工作流 → 400，不落库。
2. 串行 3 步（跨 3 个节点/智能体）→ 依次 `done`，每步 task 审计链完整，run `succeeded`。
3. 并行 fan-out 2 步 + all-join → 两步并行执行，汇合后才创建下游 task。
4. 某步失败 + `max_retries=1` → 新 attempt task 成功，run 继续。
5. 取消 run → 活动 task 进入 `cancelling → cancelled`，run `cancelled`，不伪造确认。
6. 幂等：同 idempotency_key 重放返回原 run；不同 payload → 409。
7. 专属步骤跨节点接管 → 409 `dedicated_cross_node_forbidden`。
8. 画布：拖拽、连线、环校验、保存、运行、run 时间线（真实浏览器 E2E）。
9. 审计回放：run → step → task → 事件链可按 sequence 还原。

## 9. 分阶段

- 阶段 A：本提案评审并冻结契约（含 JSON Schema、OpenAPI、验收门禁）。
- 阶段 B：控制面工作流存储/调度器/API + 审计（embro 实现，单测）。
- 阶段 C：官网拖拽画布 + run 视图（embro 实现，真实浏览器 E2E）。
- 阶段 D：三节点真实串行/并行闭环验收与证据归档；更新 AI Notes。

## 10. 业主确认（2026-12-25）

1. 采用“每步仍是普通 task、控制面做 DAG 调度”的最小实现，暂不引入 Conductor/Hatchet。
2. 步骤间只传 `result_ref`/摘要。
3. 首批真实验收：`nodeb-main` → `nodea-main` → `liusheng-main`。
4. 并发：run 上限 4、每节点 1。
