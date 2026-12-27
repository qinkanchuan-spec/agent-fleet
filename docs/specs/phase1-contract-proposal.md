# Agent Fleet 阶段 1 契约提案

- 日期：2026-12-20
- 状态：**APPROVED / MERGED**
- 批准记录：2026-12-20 22:47，项目业主在 WebChat 直接会话确认“全部按推荐默认值继续”。
- 正式决策：`docs/decisions/0002-phase1-contract.md`
- 关联评审：`docs/specs/spec-review-2026-12-20.md`
- 决策 Owner：项目业主
- 适用范围：阶段 1 双节点薄切片，以及其为阶段 2 预留的取消、接管和并发控制语义
- 实现约束：前后端代码仍必须由 `embro` 模型子助手编写；本提案不是实现授权。

> 本文档为已批准提案的保留副本。权威契约已合并进 `SPEC.md`、`openapi.yaml`、Task Schema 与验收门禁；后续修改须重新评审并记录新的 ADR。

## 1. 推荐默认值总表

| 编号 | 决策 | 推荐默认值 | 备选 | 选择影响 |
|---|---|---|---|---|
| D-01 | 任务投递 | 节点主动 pull claim，控制面事务性发放 lease | 控制面 push；push + pull 混合 | pull 更容易跨 Tailscale 重连与重复领取；push 延迟更低但需长连接与投递对账 |
| D-02 | 结果回传 | 节点提交不可变 `result_ref`，控制面原子进入 `done` | 大结果内联上传 | 引用避免账本膨胀；需约定结果存储、访问控制与保留期 |
| D-03 | 取消确认 | 节点回传 `stopped` 或 `not_started`，控制面进入 `cancelled` | 控制面直接标记取消 | 节点确认避免把仍在执行的任务误判为已停止；无法停止时需人工升级 |
| D-04 | 接管审批 | 独立审批动作；通用任务可跨健康节点，专属任务仅同节点重启 | 自动接管；专属任务人工跨节点转交 | 独立审批可审计；专属任务跨节点会涉及记忆边界，不建议本阶段支持 |
| D-05 | 注册并发 | `If-Match: card-vN` 乐观锁；状态由节点单独心跳更新 | 全量覆盖；仅版本字段无并发校验 | 防止旧注册覆盖新版本；客户端必须处理 409 |
| D-06 | 鉴权模型 | 短期 Bearer + audience + node_id 绑定 + 角色映射 | 长期静态 token；mTLS | 满足最小权限与撤销需求；具体签发系统和 token 生命周期留待安全 PoC |
| D-07 | 权限词典 | 控制面维护命名空间权限目录，任务权限必须命中目录 | 节点各自解释字符串 | 统一越权判定；增加目录维护成本 |
| D-08 | checkpoint 重试 | 重复 ID 返回 200 与 `replayed: true`；旧序号/冲突返回 409 错误码 | 全部重复返回 409 | 节点可区分成功重放与真实冲突，减少无意义重试 |

## 2. 行为矩阵

| 行为 | 触发 | 建议 API | 请求核心字段 | 响应 | 状态迁移 | 鉴权 | 重试/幂等 | 验收证据 |
|---|---|---|---|---|---|---|---|---|
| 领取任务 | 节点有空闲 worker | `POST /v1/node/tasks/claim` | `node_id`、`capabilities`、`max_tasks` | `Task[]`，每项带 lease | `pending → leased`，fencing 单调递增 | `NodeBearer`；token 的 node_id 必须等于请求 node_id | 同节点重复领取不得重复占用；lease 过期后可重新领取 | 领取流水、租约与 fencing 审计 |
| 回传结果 | 节点完成执行 | `POST /v1/tasks/{task_id}/result` | `fencing_token`、`result_ref`、`summary` | `Task` | `running/checkpointed → done` | `NodeBearer`；只允许当前 lease 所属节点 | 同 task + 同 result_ref 重复提交返回原 Task；不同结果返回 409 | 结果引用、状态事件、重复提交记录 |
| 确认取消 | 节点停止或尚未开始 | `POST /v1/tasks/{task_id}/cancellation-ack` | `fencing_token`、`outcome` | `Task` | `cancelling → cancelled` | `NodeBearer`；只允许当前 lease 所属节点 | 已 cancelled 且同结果重复提交返回原 Task；done 后返回 409 | 取消事件、节点确认、超时告警 |
| 申请接管 | 任务停滞或需人工处置 | `POST /v1/tasks/{task_id}/takeover-requests` | `reason`、`target_node_id`、可选 `target_agent_id` | `TakeoverRequest` | 不改任务状态，只写审批请求 | `ControlPlaneBearer` + `task.takeover.request` | 同请求重试需请求幂等键，避免重复审批单 | 审批请求与操作者审计 |
| 决策接管 | 审批人批准/拒绝 | `POST /v1/tasks/{task_id}/takeover-requests/{request_id}/decision` | `decision`、`reason` | `TakeoverRequest` + `Task` | 批准后任务回 `pending` 并递增 fencing；拒绝不改任务状态 | `ControlPlaneBearer` + `task.takeover.approve` | 同 decision 重放返回原结果；不同 decision 返回 409 | 审批决策、fencing 与新租约事件 |
| 注册/更新 AgentCard | 节点注册或升级卡片 | `POST /v1/agents` | AgentCard + `If-Match` | AgentCard | 不改 Task 状态 | `ControlPlaneBearer` + `agent.manage`；节点只能管理自身卡片 | 创建不带 If-Match；更新必须匹配当前 version，否则 409 | 版本冲突与最终卡片快照 |
| 上报 Agent 状态 | 节点健康/状态变化 | `PATCH /v1/agents/{agent_id}/status` | `status` | AgentCard | 不改 Task 状态 | `NodeBearer`；只能更新归属当前节点的卡片 | 同状态重放返回当前卡片；乱序 `observed_at` 不得覆盖新状态 | 心跳与状态审计 |
| 查询权限目录 | 创建任务前校验权限 | `GET /v1/permissions` | 无 | 权限项与目录版本 | 无 | `ControlPlaneBearer` + `permission.read` | 只读，可缓存至目录版本变化 | 目录版本与任务权限校验记录 |
| 回传 checkpoint | 到达安全点 | `POST /v1/tasks/{task_id}/checkpoints` | `checkpoint_id`、`sequence`、`fencing_token`、`summary` | `CheckpointReceipt` | `running → checkpointed`；恢复时 `checkpointed → running` | `NodeBearer` | 重复 ID 返回 200 + `replayed: true`；旧序号/ID 冲突返回 409 | checkpoint、租约与错误码审计 |

## 3. 建议契约草案

以下契约已获业主批准，并已合并进正式 API/Schema 草案。

### 3.1 领取任务

`POST /v1/node/tasks/claim`

```json
{
  "node_id": "node-a",
  "capabilities": ["erp.read", "report.write"],
  "max_tasks": 1
}
```

约束：

- `max_tasks` 范围 1–100，默认 1；实际容量由控制面配额与节点声明共同限制。
- 控制面在同一事务内筛选 `pending` 任务、写入 lease、递增 fencing、写入审计事件。
- 返回的每个 Task 必须包含 `lease.node_id`、`lease.fencing_token`、`lease.expires_at`。
- 通用任务按能力与权限匹配；专属任务只返回给 `target.node_id` 与 `target.agent_id` 对应的节点。
- 节点落盘 inbox 后才开始执行；领取响应丢失时，节点凭 task_id 与 fencing 重新查询，不得静默创建第二个执行者。

### 3.2 结果回传

`POST /v1/tasks/{task_id}/result`

```json
{
  "fencing_token": 7,
  "result_ref": "result://node-a/task-.../attempt-7",
  "summary": "Completed and verified"
}
```

约束：

- `result_ref` 是节点本地结果对象的引用，不是凭据；具体 URI 方案、访问控制、保留期在结果存储 PoC 中冻结。
- 控制面校验当前 fencing 与 lease 所属节点，原子写入结果引用并进入 `done`。
- 同 task、同 `result_ref` 重放返回原 Task；同 task、不同 `result_ref` 返回 409 `result_conflict`。
- 过期 fencing 返回 409 `stale_fencing_token`，迟到执行者不得改写权威账本。

### 3.3 取消确认

`POST /v1/tasks/{task_id}/cancellation-ack`

```json
{
  "fencing_token": 7,
  "outcome": "stopped"
}
```

约束：

- `outcome` 仅为 `stopped` 或 `not_started`。
- 任务必须处于 `cancelling`，且 fencing 与当前 lease 匹配。
- 已 `cancelled` 且相同确认重放返回原 Task；已 `done` 返回 409 `terminal_state_conflict`。
- 节点无法停止时不回传成功确认；控制面按超时升级为人工告警，不自动跨节点迁移专属任务。

### 3.4 接管审批

申请：

```json
{
  "reason": "Node unavailable beyond the approved window",
  "target_node_id": "node-b",
  "target_agent_id": "optional-same-node-agent"
}
```

决策：

```json
{
  "decision": "approve",
  "reason": "Approved for controlled reassignment"
}
```

约束：

- 审批人从认证身份推导，不接受请求体自报操作者。
- 通用任务批准到健康目标节点后回 `pending`，重新 claim 时使用更大的 fencing。
- 专属任务只允许同节点重启/重新执行；跨节点批准返回 409 `dedicated_cross_node_forbidden`。
- 同一审批请求只能有一个有效决策；重复相同决策返回原结果，不同决策返回 409。

### 3.5 AgentCard 并发与状态

- 创建：`POST /v1/agents` 不带 `If-Match`，服务端分配或校验 `card-v1`。
- 更新：`If-Match` 必须等于当前 `version`，例如 `card-v7`；不匹配返回 409 `version_conflict`。
- `card_hash` 校验失败返回 400 `card_hash_mismatch`。
- 状态更新与卡片配置更新分离，避免心跳覆盖 capabilities、skills 或 model_policy。
- 节点只能通过 `NodeBearer` 更新归属自身 node_id 的 AgentCard 状态。

### 3.6 权限目录

建议权限标识使用 `namespace.action` 形式，例如 `erp.read`、`report.write`、 `task.takeover.approve`。

- `GET /v1/permissions` 返回权限项、说明、允许角色与 `catalog_version`。
- 创建任务时，控制面拒绝目录中不存在的 `permission_scope` 值，返回 400 `unknown_permission`。
- Task 增加 `permission_catalog_version`，供审计回放确定当时使用的权限目录版本。
- 节点只能执行任务声明权限与本地能力目录的交集。

### 3.7 checkpoint 响应

```json
{
  "accepted": true,
  "replayed": false,
  "checkpoint": {
    "checkpoint_id": "cp-18",
    "sequence": 3,
    "created_at": "2026-12-20T14:49:00Z"
  }
}
```

错误码：

- `stale_fencing_token`
- `stale_checkpoint_sequence`
- `checkpoint_id_conflict`

## 4. 对现有草案的直接影响

根据本次批准，已同步或必须同步：

1. `docs/api/openapi.yaml`：新增 claim、result、cancellation-ack、takeover decision、status、permissions，并扩展 checkpoint 响应。
2. `docs/schemas/task.schema.json`：lease 增加 node_id；Task 增加 `permission_catalog_version`；结果与取消确认字段保持独立。
3. `docs/specs/SPEC.md`：补全投递、结果、取消、接管、并发与权限目录语义。
4. `docs/specs/acceptance-tests.md`：把 AT-102、AT-205、AT-206 与新增契约动作逐项绑定。
5. `tests/validate_contracts.py`：增加跨文件行为矩阵检查；仍需 PoC 运行时证据，结构检查不能替代验收。

## 5. 批准后的下一步

1. 完成阶段 0 其余门禁，保留业主批准与评审证据。
2. 重新复跑跨文件契约检查，确认获批动作均有 API、Schema、状态迁移与验收追踪。
3. 门禁完成后派 `embro` 模型子助手进入实现；视觉要求按 AT-307 验收。
4. 运行时行为仍须 PoC 证据，结构检查不能替代验收。
