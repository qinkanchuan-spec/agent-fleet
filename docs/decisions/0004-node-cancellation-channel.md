# ADR-0004：节点任务状态轮询与取消感知

- 状态：Accepted
- 日期：2026-12-21
- 批准者：项目业主（`gateway-owner`）
- 批准记录：WebChat 直接会话选择“批准节点状态轮询端点”
- 关联提案：`docs/specs/node-cancellation-channel-proposal.md`

## 决策

1. 新增 `GET /v1/node/tasks/{task_id}?fencing_token=...`。
2. 仅 `NodeBearer` 且 token 绑定节点等于当前 `lease.node_id`、fencing 匹配时返回 Task。
3. 非当前租约节点返回 404，避免任务存在性泄露；过期或不匹配 fencing 返回 409 `stale_fencing_token`。
4. 节点适配器轮询该端点，发现 `cancelling` 后协作停止并调用既有 `cancellation-ack`。
5. 该端点为只读，不替代控制面角色的任务查询、审计或管理接口。

## 边界

- 不授权公网访问、push、部署或节点配置修改。
- 真实 Gateway executor 与节点 Token 签发仍留安全 PoC。
- 节点适配器实现仍由 `embro`（`aihubmix/muse-ember-1.1`）完成。
