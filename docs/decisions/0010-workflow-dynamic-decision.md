# ADR-0010：工作流动态决策（条件分支 + 规则兜底）

- 状态：已批准并已实现（本地 2026-12-25，未 push；真实节点适配器升级待部署）
- 提案：`docs/specs/workflow-dynamic-decision-proposal.md`
- 关联：ADR-0009

## 决策

1. 步骤可声明 `decision`（枚举 allowed）与 `branches`（when → goto）、`default_goto`；全部可选，旧 spec 行为不变。
2. 决策来源（方案 C）：主路径为智能体输出结构化 `FLEET_DECISION: <value>`，由节点适配器解析并随 task result 上报 `decision`；兜底为控制面按 `summary_contains` / `summary_prefix` / `summary_equals` 规则匹配，再落到 `default_goto`。
3. 条件只支持白名单操作符（decision 精确匹配、summary 字符串匹配），不做表达式求值、不执行脚本。
4. 分支未选中的步骤标记 `skipped`（`skip_reason=branch_not_taken`），不导致 run 失败；因前驱失败/跳过产生的 skipped 仍按原语义让 run 失败。
5. 回边允许但受 run 级 `max_iterations`（缺省 3，范围 1..10）约束，超限 run 失败 `loop_limit_exceeded`。
6. 审计新增 `workflow_step.decision` / `workflow_step.skipped`，不记录 prompt 正文；OpenAPI、schema、官网画布与时间线同步更新。

## 边界

- 不做动态增删步骤、不做脚本节点、不承诺 exactly-once。
- 适配器只解析受控标记行，不解释用户文本。
- 专属步骤仍按 `target.node_id` 锁定，不因分支跨节点迁移。
