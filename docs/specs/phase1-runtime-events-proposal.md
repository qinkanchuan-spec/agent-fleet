# Agent Fleet 阶段 1 运行事件契约提案

- 日期：2026-12-20
- 状态：**APPROVED / MERGED**
- 批准记录：2026-12-20 22:55 后，项目业主选择“批准 D-09、D-10”。
- 正式决策：`docs/decisions/0003-runtime-events.md`
- 关联：`docs/decisions/0002-phase1-contract.md`
- 决策 Owner：项目业主
- 目的：闭合 `leased → running → checkpointed/done/failed` 状态机与 API 之间的缺口

## 1. 缺口

当前 SPEC 要求任务经过 `running`，但 OpenAPI 没有节点上报开始执行或失败的端点。本地薄切片因此接受了 `leased → done` 和 `leased → checkpointed`，这与正式状态机不一致，不能长期保留。

业主已批准下列推荐默认值，权威契约已合并进 SPEC、OpenAPI 与验收门禁。

## 2. 推荐默认值

### D-09：开始执行

`POST /v1/tasks/{task_id}/running`

请求：

```json
{
  "fencing_token": 7
}
```

响应：`200 Task`，状态 `leased → running`。

约束：

- 仅当前 lease 所属节点可调用。
- 相同 fencing 重复调用返回当前 Task，不重复写状态事件。
- 过期 fencing 返回 409 `stale_fencing_token`。
- `checkpointed → running` 表示从最近 checkpoint 恢复，允许同一节点重新开始。

### D-10：失败回传

`POST /v1/tasks/{task_id}/failed`

请求：

```json
{
  "fencing_token": 7,
  "error": {
    "code": "node_error",
    "message": "Execution stopped with a retryable node error",
    "retryable": true
  }
}
```

响应：`200 Task`，状态 `leased/running/checkpointed → failed`。

约束：

- 仅当前 lease 所属节点可调用。
- 相同 fencing + 相同 error 重放返回当前 Task；不同 error 返回 409 `failure_conflict`。
- `retryable=true` 时保留现有 `POST /v1/tasks/{task_id}/retry` 人工/自动重试入口。
- `retryable=false` 不自动进死信；死信策略仍留阶段 2 的 AT-207，不在本提案擅自定义重试上限。
- 过期 fencing 返回 409 `stale_fencing_token`。

## 3. 备选方案

| 方案 | 优点 | 缺点 |
|---|---|---|
| 独立 running/failed 端点（推荐） | 与状态机一一对应，审计清晰 | 增加两个节点回传端点 |
| 通用 `/events` 端点 | 扩展事件类型方便 | 事件枚举与状态迁移更容易失控 |
| 继续允许 leased 直接完成 | 端点少 | 与 SPEC 状态机冲突，无法证明执行生命周期 |

## 4. 影响

批准后已同步：

- `docs/api/openapi.yaml`：新增两个路径与请求 Schema。
- `docs/specs/SPEC.md`：补齐开始/失败迁移与幂等语义。
- `docs/schemas/task.schema.json`：无需新增 Task 字段，error 已存在。
- `docs/specs/acceptance-tests.md`：新增 AT-112（开始执行）与 AT-113（失败回传）。
- 后端薄切片：移除 `leased → done/checkpointed` 的兼容路径，改为必须先 `/running`。

## 5. 批准后的下一步

1. 派 `embro` 子助手实现两个端点并移除 `leased` 直接完成/checkpoint 的兼容路径。
2. 新增 AT-112/AT-113 运行时测试，复跑全部本地检查。
3. 死信、自动重试上限与取消告警仍留阶段 2，不在本次扩大范围。
