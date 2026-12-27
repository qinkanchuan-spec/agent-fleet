# Agent Fleet 节点取消通道契约提案

- 日期：2026-12-21
- 状态：**APPROVED / MERGED**
- 批准记录：项目业主选择“批准节点状态轮询端点”
- 正式决策：`docs/decisions/0004-node-cancellation-channel.md`

## 决策

新增：

```http
GET /v1/node/tasks/{task_id}?fencing_token=7
```

- 鉴权：`NodeBearer`。
- 返回：当前 Task JSON。
- 仅当前 `lease.node_id` 与 fencing 均匹配时返回 200。
- 非当前租约节点返回 404，避免任务存在性泄露。
- 过期或不匹配 fencing 返回 409 `stale_fencing_token`。
- 节点适配器轮询 `state == cancelling`，协作停止后调用 `POST /v1/tasks/{task_id}/cancellation-ack`。

## 影响

- OpenAPI 增加节点状态路径与 `NodeFencingToken` 查询参数。
- SPEC 增加节点取消感知语义。
- 验收增加 AT-114。
- 节点适配器移除“只能本地钩子感知取消”的限制，改为轮询控制面状态。

本端点只读，不扩大节点写权限，不替代控制面管理查询。
