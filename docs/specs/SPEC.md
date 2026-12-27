# Agent Fleet 规格说明书

- 状态：SPEC_DRAFT
- 版本：0.4.0-draft
- 日期：2026-12-20
- 适用范围：上海云控制面、Example官网管理入口、多节点本地执行适配器

## 1. 目标

在保留每个节点独立 OpenClaw Gateway、智能体、记忆、技能、工作区、渠道和凭证的前提下，建设可注册、可发现、可调度、可审计、可恢复的逻辑智能体网络。

当前规模为 30 个逻辑智能体，远期约 300 个；不代表常驻聊天、进程或同时执行的任务。

## 2. 非目标

- 不接管或替换节点本地 Gateway。
- 不跨节点复制专属智能体记忆。
- 不承诺 OpenClaw 原生分布式接管、通用 foreground checkpoint 或 exactly-once。
- 不把商店技能、未审插件或外部 SaaS 作为核心任务链依赖。
- 不在本阶段部署生产工作流引擎或修改现网配置。

## 3. 系统边界与权威来源

### 3.1 上海云控制面

唯一权威来源，负责：

- AgentCard 注册、版本、发现与能力索引。
- 任务创建、状态机、调度、租约和 fencing。
- checkpoint/事件接收、outbox/inbox 对账与审计。
- 接管审批、配额、预算和看板聚合。

### 3.2 Example官网

面向用户的可视化与受控操作入口：

- 智能体地图、节点聚合、能力检索、任务进度和告警。
- 调用上海云 API 进行派单、取消、重试、接管申请等操作。
- 不持有第二套注册表，不直接连接节点执行接口。

### 3.3 节点本地面

- 本地 Gateway 与专属智能体持续独立运行。
- 节点执行适配器接收任务、调用本地能力、持久化 checkpoint/outbox。
- 凭据仅由节点本地秘密库解析；云端只接收 `credential_ref`。

### 3.4 官网体验与实现约束

- 本项目前后端代码必须派 `embro` 模型子助手编写；若该模型不可用，须停止并请业主确认，不得静默替换。
- 官网必须达到高颜值、具备科技感的产品级视觉标准，主界面采用 Glassmorphism 玻璃拟态质感。
- 玻璃拟态通过半透明层次、背景模糊、边缘高光与轻微折射营造材质感，同时保证文字对比度、信息可读性和交互反馈。
- 提供可交互、有动感的 3D 智能体地图：支持节点聚合、任务链路、状态变化、视角过渡与点击详情，不能只是静态 3D 示意图。
- 3D 地图是控制面数据的可视化层，不持有本地注册表副本，不直连节点执行接口。
- 视觉与 3D 效果不得掩盖或绕过权限、审计、秘密保护和性能门禁；动效应支持减弱动画偏好并避免无意义持续渲染。

## 4. 逻辑架构

```text
用户 → Example官网 → 上海云控制面 API → 持久工作流/任务账本
                                            ↓
                              Tailscale + 节点身份认证
                                            ↓
                         节点执行适配器 → 本地 Gateway/worker
                                            ↓
                               checkpoint/outbox → 控制面
```

通信参考 A2A/AgentCard 形态；持久执行优先 PoC Conductor OSS，Hatchet 作为替代。Dapr Agents 仅在需要大规模 Actor/Kubernetes 时评估。

## 5. AgentCard

机器可读契约见 `docs/schemas/agentcard.schema.json`。

必需信息：

- `card_hash`：对除 `card_hash`、`status`、`updated_at` 外的卡片字段，按 JSON Canonicalization Scheme（RFC 8785）序列化后计算 SHA-256。它用于完整性校验，不替代节点身份认证或数字签名。
- `status` 与 `updated_at`：由控制面维护；节点提交注册时提供的值仅作为初始声明，最终值以控制面账本为准。
- `agent_id`：全局唯一逻辑智能体 ID。
- `node_id`：归属节点。
- `mode`：`dedicated` 或 `generic`。
- `capabilities`：调度匹配能力。
- `memory_scope`：默认且专用任务限定为 `node-local`。
- `credential_ref`：可选，仅本地解析的引用。
- `status`：`online`、`busy`、`offline`、`draining`。
- `version`、`card_hash`、`updated_at`。

AgentCard 不得包含 token、密码、私钥、Cookie 或完整凭据内容。

注册与更新采用乐观锁：创建不带 `If-Match`；更新必须携带与当前 `version` 相同的 `If-Match`，否则返回 409 `version_conflict`。`card_hash` 不匹配返回 400 `card_hash_mismatch`。卡片配置更新与状态心跳分离，节点只能更新归属自身 `node_id` 的卡片状态；乱序心跳不得覆盖较新状态。

## 6. Task

机器可读契约见 `docs/schemas/task.schema.json`。

任务必须包含：

- `task_id`、`idempotency_key`、`mode`、`target`。专属任务的 `target.node_id` 与 `target.agent_id` 必填；通用任务的 `target.node_id` 可选，省略时表示可由任意满足能力与权限条件的健康节点承接。
- `input`、`acceptance`、`budget` 与 `permission_scope`；其中 `budget.time_limit_seconds` 为必填超时，`token_limit` 可选。控制面写入当前 `permission_catalog_version`，未知权限拒绝创建。
- 当前状态、租约、fencing token、checkpoint 和结果引用按状态出现；`done` 状态必须有 `result_ref`。租约必须记录实际承接节点 `lease.node_id`，专属任务还记录 `lease.agent_id`。

幂等键作用域为“已认证调用方身份 + `idempotency_key`”。请求按 RFC 8785 规范化后比较；相同 key、相同规范化请求返回原任务，不重复创建；相同 key、不同请求返回 409。幂等记录保留期限不得短于对应任务与审计记录的保留期限。

### 6.1 状态机

```text
pending → leased → running → checkpointed → done
            │          │          │
            │          ├──────────┴→ failed → retrying → pending
            │          └→ dead
            ├→ cancelled
            └→ cancelling → cancelled
failed / retrying → cancelled
```

- `checkpointed` 是运行中的可恢复进度标记，不一定是终态；恢复执行时先回到 `running`。
- 节点通过 claim 领取任务时，控制面事务性完成 `pending → leased`、分配 `lease.node_id` 并递增 fencing。
- 节点通过 `/v1/tasks/{task_id}/running` 上报开始执行，完成 `leased → running`；从 checkpoint 恢复时允许 `checkpointed → running`。相同 fencing 重复调用幂等。
- 节点通过 `/v1/tasks/{task_id}/failed` 回传结构化错误，完成 `leased/running/checkpointed → failed`；相同错误重放幂等，不同错误返回 409 `failure_conflict`。
- 节点回传有效结果时，控制面原子完成 `running/checkpointed → done`；相同 `result_ref` 重放返回原任务，不同结果返回 409 `result_conflict`。
- `cancelling` 表示取消请求已持久化但尚未收到节点停止确认；节点回传 `stopped` 或 `not_started` 后才能进入 `cancelled`。无法停止时升级人工告警，不伪造成功确认。
- 接管审批批准后任务回到 `pending` 并使用更大的 fencing 重新领取；通用任务可跨健康节点，专属任务仅允许同节点重启/重新执行，跨节点批准返回 409 `dedicated_cross_node_forbidden`。
- `done`、`dead`、`cancelled` 为终态。取消、接管和人工审批必须记录事件，不得直接覆盖历史。
- 所有状态迁移带单调递增的任务账本 `sequence`。checkpoint 另有独立单调递增序号，不与任务账本序号混用。
- 通用任务可在 lease 过期后由其他节点重跑；专属任务不得静默迁移。

### 6.2 投递与副作用语义

- 目标语义：at-least-once 投递 + 幂等执行。
- 每个任务使用 `idempotency_key`；外部副作用必须按键去重或通过业务去重表/补偿实现。
- lease 过期后新的执行者可获得更大的 fencing token。
- 控制面拒绝过期 fencing token 的迟到写入。
- fencing 只能防止旧执行者写权威账本，不能单独阻止已经发生的外部副作用。

## 7. Checkpoint、Outbox 与 Inbox

- checkpoint 由节点适配器在安全点写入本地持久存储，并向控制面提交摘要。
- checkpoint 序号按任务独立递增；重复 `checkpoint_id` 重放返回已接受结果，较旧或冲突的 checkpoint 不得覆盖较新的进度。
- 节点 outbox 持久化待回传事件；控制面按事件 ID 去重。
- 结果通过不可变 `result_ref` 回传；引用方案、访问控制与保留期在结果存储 PoC 中冻结。
- 节点通过 `GET /v1/node/tasks/{task_id}?fencing_token=...` 轮询当前租约任务状态；发现 `cancelling` 后协作停止并回传 cancellation-ack。非当前租约节点返回 404，过期 fencing 返回 409。
- checkpoint 重复提交返回 200 与 `replayed: true`；`stale_fencing_token`、`stale_checkpoint_sequence`、`checkpoint_id_conflict` 返回 409。
- 控制面 outbox 持久化待下发任务；节点 inbox 持久化待执行任务。
- 断网只延迟投递，不构成“必达”证明；磁盘损坏、备份失效仍需单独处置。
- 通用任务可在 lease 过期后由其他节点重跑；专属任务不得静默迁移。

## 8. API 契约

草案见 `docs/api/openapi.yaml`。API 分为：

- AgentCard 注册、查询、状态心跳与地图聚合。
- Task 创建、查询、节点领取、节点状态轮询、开始执行、失败回传、取消、取消确认、重试、结果回传与接管审批。
- checkpoint 与事件上报。
- 权限目录查询。
- 审计查询。

阶段 1 契约由 ADR-0002 批准，运行事件由 ADR-0003 批准，节点取消通道由 ADR-0004 批准，原始提案分别保留在 `docs/specs/phase1-contract-proposal.md`、`docs/specs/phase1-runtime-events-proposal.md` 与 `docs/specs/node-cancellation-channel-proposal.md`。节点领取、结果、取消确认和 checkpoint 使用 `NodeBearer`；官网与控制面管理操作使用 `ControlPlaneBearer`。

官网与节点使用不同身份和权限边界。API 草案以 `ControlPlaneBearer` 表示控制面/官网身份，以 `NodeBearer` 表示节点适配器身份；签发方、audience、token 生命周期与角色映射仍待安全 PoC 确认。节点身份只可访问被授权节点自身任务的回传接口，不得调用管理接口。

## 9. 安全要求

- 官网必须登录；查看、派单、接管和管理分角色授权。
- Bearer token 必须短期有效、绑定 audience 与角色；节点 token 还必须绑定 `node_id`，只能访问该节点自身任务与卡片状态。具体签发系统与 token 生命周期在安全 PoC 冻结。
- 接管审批使用独立角色，操作者从认证身份推导，不接受请求体自报。
- 跨节点流量优先使用 Tailscale 私有网络，并验证节点身份。
- 浏览器、注册表、日志、Git 和审计导出不得出现凭证明文。
- 所有派单、取消、重试、接管和配置变更必须留可回放审计。
- 节点适配器仅允许调用声明的能力和凭证引用。
- 商店技能与未审插件不得进入核心任务链。

## 10. 非功能要求

以下目标需在压测后由业主评审确认，当前不填造实测值：

| 项目 | 目标 | 状态 |
|---|---|---|
| 300 AgentCard 注册 | 可完成注册、索引与分页查询 | 待压测 |
| 发现延迟 | P50/P95/P99 有明确目标并达标 | TBD |
| 稳态并发 | 由节点数与 worker 池容量决定 | 待压测 |
| 故障恢复 | 断网、重启、关机场景有演练证据 | 待演练 |
| 备份恢复 | 控制面账本与节点 checkpoint 可恢复 | 待演练 |
| 可观测性 | 任务可定位、事件可回放、告警可去重 | 待实现 |

## 11. 分阶段实施

1. **阶段 0：规格评审**。冻结 API、Schema、状态机与验收标准。
2. **阶段 1：双节点薄切片**。跑通派单、执行、checkpoint、结果回传。
3. **阶段 2：恢复与幂等**。断网、重启、重复投递、fencing 接管演练。
4. **阶段 3：30 逻辑智能体**。地图、检索、权限、批量入网与低 token 心跳。
5. **阶段 4：约 300 逻辑注册**。压测、容量记录与全故障矩阵演练。

任一阶段门禁未过，不进入下一阶段。

## 12. 验收

以 `docs/specs/acceptance-tests.md` 为准。测试必须区分：

- 已实测通过。
- 仅设计目标。
- 尚未验证。

## 13. 已知风险

- 第三方工作流引擎尚未在本环境 PoC。
- 节点记忆不可跨节点迁移，专属任务长期离线时只能等待或人工确认转交。
- Tailscale/网络断连可能导致回调丢失，必须依赖持久化与对账。
- A2A Gateway README 示例将 peer token 写入 `TOOLS.md`，存在秘密扩散风险，禁止照搬。
- Hub Git 当前受私钥缺失与主机密钥未匹配阻塞。
