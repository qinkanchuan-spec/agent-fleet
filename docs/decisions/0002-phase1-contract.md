# ADR-0002：阶段 1 任务投递、回传、取消、接管与并发契约

- 状态：Accepted
- 日期：2026-12-20
- 批准者：项目业主（`gateway-owner`）
- 批准记录：2026-12-20 22:47，WebChat 直接会话：“全部按推荐默认值继续”
- 关联提案：`docs/specs/phase1-contract-proposal.md`
- 关联规格：`docs/specs/SPEC.md`、`docs/api/openapi.yaml`、`docs/schemas/task.schema.json`

## 决策

批准提案 D-01 至 D-08：

1. 节点通过 pull claim 领取任务，控制面事务性发放 lease 与单调递增 fencing token。
2. 节点回传不可变 `result_ref`，控制面原子进入 `done`；重复相同结果幂等返回，不同结果冲突返回 409。
3. 取消采用节点确认语义，`stopped` 或 `not_started` 后才能进入 `cancelled`；无法停止时升级人工告警。
4. 接管采用独立审批；通用任务可跨健康节点，专属任务仅允许同节点重启/重新执行，禁止静默或跨节点迁移。
5. AgentCard 更新采用 `If-Match: card-vN` 乐观锁；卡片配置与节点状态心跳分离更新。
6. 采用短期 Bearer、audience、node_id 绑定与角色映射；具体签发系统与 token 生命周期在安全 PoC 冻结。
7. 控制面维护命名空间权限目录；Task 记录 `permission_catalog_version`，未知权限拒绝创建。
8. checkpoint 重复 ID 返回 200 与 `replayed: true`；旧序号、ID 冲突或过期 fencing 返回明确 409 错误码。

## 边界

- 本 ADR 只确认契约与架构默认值，不代表阶段 1 已实现或运行验收通过。
- 不授权 push、部署、节点配置修改或扩大节点执行权限。
- 前后端实现必须派 `embro` 模型子助手；官网视觉与动感 3D 地图按 AT-307 验收。
- 阶段 0 其余门禁未完成前，不进入生产实现。
