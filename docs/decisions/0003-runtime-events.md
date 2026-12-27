# ADR-0003：补齐阶段 1 开始执行与失败回传契约

- 状态：Accepted
- 日期：2026-12-20
- 批准者：项目业主（`gateway-owner`）
- 批准记录：2026-12-20 22:55 后，WebChat 直接会话选择“批准 D-09、D-10”
- 关联提案：`docs/specs/phase1-runtime-events-proposal.md`

## 决策

1. 新增 `POST /v1/tasks/{task_id}/running`，节点凭当前 fencing 上报开始执行，完成 `leased → running`；从 checkpoint 恢复时允许 `checkpointed → running`。
2. 新增 `POST /v1/tasks/{task_id}/failed`，节点凭当前 fencing 回传结构化错误，完成 `leased/running/checkpointed → failed`。
3. 两个端点仅允许当前 lease 所属节点调用；过期 fencing 返回 409。
4. 相同开始事件重复调用返回当前 Task；相同失败事件重放返回当前 Task，不同错误返回 409 `failure_conflict`。
5. 后端薄切片移除 `leased → done` 与 `leased → checkpointed` 的兼容路径，必须先上报 running。

## 边界

- 本 ADR 不定义死信上限、自动重试次数或取消无法停止的告警策略；这些仍按阶段 2 门禁另行评审。
- 不授权 push、部署、节点配置修改或扩大节点执行权限。
- 实现仍由 `embro`（`aihubmix/muse-ember-1.1`）子助手完成。
