# 智能体消息总线与动态任务变更提案（阶段 1 + 阶段 2）

- 日期：2026-12-25
- 状态：业主已批准阶段 1 + 阶段 2 一起做（需真实浏览器实操、审计通过后交付）
- 关联：ADR-0009（工作流）、ADR-0010（动态决策）

## 1. 目标

1. 阶段 1：同一工作流 run 内，步骤之间可以通过上海云控制面互相发消息（聊天/协商/回复），消息可靠投递、可审计、有上限、有兜底。
2. 阶段 2：智能体可提交受控的“任务变更提议”（改未开始步骤的输入、改下一步、新增子步骤、取消步骤/run、请求重派），由控制面按白名单校验并裁决；重派必须人工审批。
3. 所有消息与变更只经上海云控制面，节点保留独立 Gateway/智能体/记忆；不把 OpenClaw 说成原生分布式。

## 2. 阶段 1：消息总线

### 2.1 数据模型（agent_messages）

| 字段 | 说明 |
| --- | --- |
| message_id | `msg-<32hex>`，幂等键 |
| run_id / workflow_id | 所属 run |
| from_step_id / from_agent_id / from_node_id | 发送方（节点凭证绑定，不可冒充） |
| to_step_id / to_agent_id | 接收方（同一 run 内的步骤或同节点已注册智能体） |
| kind | `chat` / `proposal` / `reply` |
| body | 文本，≤ 2048 字节 |
| payload | JSON（proposal 用），≤ 4096 字节 |
| correlation_id | 回复所对应的 message_id |
| state | `queued` / `delivered` / `acked` / `failed` / `expired` |
| attempts | 投递次数，最多 3 |
| lease_expires_at | 投递租约，过期未 ack 可重投 |
| expires_at | 消息过期时间（默认创建后 300s） |
| created_at / delivered_at / acked_at | 时间戳 |

### 2.2 API

- `POST /v1/workflow-runs/{run_id}/messages`（节点凭证或 dispatcher）：创建消息。
  - 校验：run 存在且非终态；from_step 属于该 run 且状态为 running/succeeded；to_step 属于同一 run（阶段 1 仅同 run）；kind 合法；body/payload 大小；run 级上限（≤20 条、链式往返 ≤6 轮）；同一 message_id 重复提交幂等返回原消息。
  - 审计 `agent_message.created`（只记 id/from/to/kind/大小，不记正文）。
- `GET /v1/workflow-runs/{run_id}/messages`（viewer）：按时间列出消息（含正文，用于官网时间线）。
- `GET /v1/node/messages?node_id=`（节点凭证）：本节点待投递消息（queued/租约过期的 delivered）。
- `POST /v1/node/messages/{message_id}/ack`（节点凭证）：`{status:"delivered"|"acked"|"failed", error?}`；delivered 续租，acked 终态，failed 记录错误并允许重投（attempts+1）。
- `POST /v1/node/messages/{message_id}/reply` 可由节点直接 `POST .../messages` 带 correlation_id 完成（同一入口）。

### 2.3 节点适配器投递

- 适配器每轮循环（复用现有 poll 间隔）拉取本节点消息；对每条消息：
  1. 校验目标智能体属于本节点；解析本地 gateway agent id（复用 gateway agent map）。
  2. 调用 gateway CLI（固定 argv，复用 gateway_executor 安全约束）在独立会话 `agent:<local>:fleet-msg-<message_id>` 投递消息文本；超时/失败按 §4 兜底。
  3. ack：成功 `acked`；可重试错误保持 `delivered` 等租约过期；不可重试 `failed`。
  4. 若消息 kind=`chat` 且 `reply_expected=true`，把 gateway 最终文本作为 `reply` 消息回给发送步骤（受同一 run 上限约束）。
- 消息正文不写日志、不进审计。

## 3. 阶段 2：动态任务变更（提议 → 裁决）

### 3.1 提议（kind=proposal 的 payload）

```json
{"proposal_id":"prop-<32hex>","action":"update_input|set_next|add_step|cancel_step|cancel_run|request_reassign","target_step":"s3","input":{...},"step":{...},"reason":"..."}
```

- `update_input`：只能改尚未开始（pending/ready 且无 task）步骤的 input；模板仍只允许 `run.input.*` / `steps.<id>.result_ref` / `steps.<id>.summary`。
- `set_next`：只能改尚未开始步骤的 `default_goto`（或 branch 的 goto）；不能造成非法 goto。
- `add_step`：向 run 增加一个步骤（步骤定义同 workflow spec 规则，含 target/mode/input/acceptance/budget/permission_scope；专属步骤目标节点必须在线且属于同一 run 的节点范围）；新步骤进入 `workflow_run_extra_steps` 覆盖表，不修改原 workflow 定义。
- `cancel_step`：取消 pending/ready/running 的步骤（running 走既有取消通道）。
- `cancel_run`：走既有取消流程。
- `request_reassign`：只记录为 `pending_approval`，需 dispatcher/takeover-approver 通过 API 审批后才生效；专属步骤不得静默跨节点迁移。

### 3.2 裁决规则

- workflow spec 新增 `dynamic`: `{"enabled": true, "allowed_actions": ["update_input","set_next","add_step","cancel_step","cancel_run"], "max_changes": 5}`；缺省 `enabled=false`（旧 spec 行为不变），画布新建工作流默认启用。
- 只有 run 非终态、发送步骤属于该 run、action 在 allowed_actions、未超过 max_changes 时才应用；否则 `rejected` 并审计 `workflow_change.rejected`（原因）。
- 应用后写审计 `workflow_step.updated` / `workflow_step.added` / `workflow_step.cancelled` / `workflow_run.cancel_requested` / `workflow_change.pending_approval`；不记正文。
- 幂等：proposal_id 唯一；重复提交返回首次结果。
- 运行时间线展示变更记录。

## 4. 故障与兜底（必须实现并测试）

1. 消息投递租约：adapter 领取消息设置 `delivered` + 租约（默认 60s）；节点/智能体挂掉未 ack → 租约过期后重新 `queued`，attempts+1，最多 3 次；仍失败 → `failed`，审计 `agent_message.failed`，官网可见死信列表；不阻塞 run。
2. 目标节点离线/失联：消息保持 queued 直到 `expires_at`（300s）→ `expired` + 审计；run 继续按既有步骤超时/决策兜底走。
3. 消息链路上限：单 run 20 条、往返 6 轮、单条 2KB、payload 4KB；超限拒绝并审计 `agent_message.limit_exceeded`，run 不失败。
4. 智能体任务中挂掉/失联：
   - task lease 过期（既有）→ dedicated 任务仅同节点同智能体可重认领；节点失联超过阈值 → 步骤按既有 `gateway_timeout`/`node_unavailable` 走 `on_failure`（fail 则 run failed，continue 则跳过下游）。
   - run 级 `deadline_at` 兜底：超时取消活动任务并 run failed `run_timeout`。
   - 等待回复的智能体挂掉：回复消息进其队列，过期后 `expired`；提议不依赖发送方在线（控制面收到即裁决）。
5. 提议应用失败：校验不通过 → `rejected` + 原因；应用后步骤变化对后续调度幂等（重复 tick 不重复应用）。
6. 循环/成本：消息上限 + 往返轮次上限 + 步骤 budget/time_limit + run deadline 四层限制；不做无限对话。
7. 幂等与去重：message_id / proposal_id 幂等；adapter 按 message_id 去重，重复投递不重复执行。

## 5. 官网

- 运行详情时间线下方增加“智能体消息”区：按时间显示 from→to、kind、正文（只读）、状态（queued/delivered/acked/failed/expired）、失败/过期原因；`proposal` 显示 action 与 applied/rejected/pending_approval 状态。
- 画布属性面板增加 `dynamic.enabled` 与 `allowed_actions` 开关；`request_reassign` 的审批入口在时间线（approver 角色可见）。
- 消息/变更只消费控制面 API，不另建注册表，不写 localStorage。

## 6. 验收门禁

1. 单测：消息创建/幂等/上限/过期/租约重投/ack/死信；同 run 校验与越权；提议校验与白名单；各 action 应用与审计；重派需审批；旧 spec（dynamic 缺省 false）行为不变。
2. 适配器单测：拉取、投递（假 CLI）、ack、重试、去重、离线节点消息过期（用假时钟/注入时间）。
3. 真实浏览器 E2E：画布启用 dynamic → 建两步工作流 → 步骤 A 发消息/提议改步骤 B 输入或加步骤 → 运行 → 时间线显示消息与变更、审计可查 → 刷新后可回看。
4. 故障演练：模拟节点失联/消息不 ack，验证租约重投、过期、死信与 run 兜底（隔离预览环境，不动生产节点）。
5. 全量回归、契约、秘密扫描、JS 语法、双副本一致、`git diff --check` PASS。

## 7. 非目标

- 跨 run / 跨租户 / 任意智能体自由聊天（阶段 1 仅同一 run 内）。
- 智能体直接改工作流定义（只允许 run 级覆盖表）。
- 人工审批 UI 的完整工作流（本轮只做时间线入口与 API）。
