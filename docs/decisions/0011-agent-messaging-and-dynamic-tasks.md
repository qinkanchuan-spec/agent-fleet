# ADR-0011：智能体消息总线与动态任务变更（阶段 1 + 2）

- 状态：已批准并已实现阶段 1 + 2（本地 2026-12-25，未 push；真实浏览器验收通过，节点适配器新版本待部署）
- 提案：`docs/specs/agent-messaging-and-dynamic-tasks-proposal.md`
- 关联：ADR-0009、ADR-0010

## 决策

1. 上海云控制面新增 `agent_messages` 消息总线：同一 workflow run 内步骤间可发 `chat` / `proposal` / `reply` 消息；节点适配器轮询本节点待投递消息并经 gateway 投递到目标智能体独立会话。
2. 阶段 2：智能体可提交受控变更提议（`update_input` / `set_next` / `add_step` / `cancel_step` / `cancel_run` / `request_reassign`），控制面按 workflow `dynamic.allowed_actions` 白名单裁决；重派只记录待审批，不自动生效；`add_step` 写入 run 级覆盖表，不改原 workflow 定义。
3. 兼容：旧 workflow spec 无 `dynamic` 字段时 `enabled=false`，行为与现在完全一致；画布新建工作流默认启用并允许前 5 个 action。
4. 故障兜底：消息租约（60s）+ 最多 3 次重投 + 300s 过期 + 死信 + 审计；节点失联时消息过期不阻塞 run，任务按既有 lease/超时/on_failure 与 run deadline 兜底；单 run 20 条 / 6 轮 / 2KB 上限防循环与成本失控。
5. 审计只记消息/变更元数据（id、from、to、kind、大小、结果、原因），不记正文与 prompt；消息正文不写日志、不进 localStorage。
6. 官网时间线显示消息与变更记录及状态；画布提供 dynamic 开关；审批入口在时间线（approver 角色）。

## 边界

- 阶段 1 仅同一 run 内消息，不做跨 run/跨租户自由聊天。
- 智能体不能直接改工作流定义，只能经控制面白名单裁决的 run 级变更。
- 专属步骤不得静默跨节点迁移；重派必须人工审批。
- 不承诺 exactly-once；消息与提议按 message_id / proposal_id 幂等。
