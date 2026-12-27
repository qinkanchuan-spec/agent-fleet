# 工作流动态决策提案（条件分支 + 规则兜底）

- 日期：2026-12-25
- 状态：业主已确认方向 C（智能体输出结构化决策为主，控制面白名单规则兜底），待 ADR 冻结后实施
- 关联：ADR-0009（工作流编排）、`docs/specs/workflow-orchestration-proposal.md`

## 1. 目标

工作流按步骤的实际结果动态选择后续路径，避免把条件写死在 prompt 里：

- 由智能体在完成任务时输出受控的 `decision`（枚举值），控制面按白名单规则路由到对应分支。
- 智能体未输出或步骤未声明决策时，控制面按步骤上声明的 `summary` 规则兜底；仍无匹配则走 `default_goto`。
- 不引入任意表达式求值、不执行用户代码、不执行模板里的 JS/Python。

## 2. 规格扩展（workflow spec，全部可选，向后兼容）

步骤新增字段：

```json
{
  "decision": {"key": "route", "allowed": ["approve", "reject", "retry"]},
  "branches": [
    {"when": {"decision": "approve"}, "goto": "s3"},
    {"when": {"decision": "reject"}, "goto": "s4"},
    {"when": {"summary_contains": "通过"}, "goto": "s3"}
  ],
  "default_goto": "__end__"
}
```

- `decision.allowed`：允许的决策值，1..8 个，`^[a-z][a-z0-9_]{0,31}$`；`key` 仅作审计标签。
- `branches[].when`：只允许以下键之一：
  - `decision`：字符串，必须属于 `decision.allowed`；
  - `summary_contains` / `summary_prefix` / `summary_equals`：长度 1..128 的字符串，对步骤 summary 做大小写敏感匹配。
- `branches[].goto`：`step_id`、`"__end__"` 或 `"__fail__"`。
- `default_goto`：同上，缺省 `"__end__"`。
- 匹配优先级：`decision` 规则（按 branches 顺序）→ `summary_*` 规则（按顺序）→ `default_goto`。
- 回边（goto 指向本步骤之前/自身）允许，但受 run 级 `max_iterations` 约束（缺省 3，范围 1..10），超过则 run `failed`，error `loop_limit_exceeded`。

## 3. 决策产生与上报

1. 控制面在创建步骤 task 时，把 `decision` 声明写入 task input 的受控保留字段 `_fleet_decision`（不进入用户 prompt 模板渲染）。
2. 适配器 gateway executor 调用 gateway 时，若存在 `_fleet_decision`，在消息末尾追加固定后缀：
   `[fleet] 完成后最后一行输出 FLEET_DECISION: <value>，可选：a|b|c`；并从 CLI 最终文本解析最后一条 `FLEET_DECISION: <value>`。
3. 解析值必须属于 allowed，否则忽略（不伪造决策）。适配器在结果上报中附带 `decision`。
4. 控制面 `POST /v1/tasks/{id}/result` 增加可选字段 `decision`（字符串，≤32）；若该 task 的 `_fleet_decision` 存在而 decision 不在 allowed 内 → 400 `invalid_decision`，不改变任务状态。
5. 兜底：任务没有 decision 时，控制面用 `summary` 规则与 `default_goto` 路由。

## 4. 调度语义

- 分支步骤成功后立即评估并记录 `workflow_step.decision` 审计：`{run_id, step_id, decision, matched_rule, goto}`。
- 被分支指向的步骤默认 `selected=0`（仅当至少一个分支指向它时）；被选中时 `selected=1`。
- 未被选中且依赖已终结的步骤标记 `skipped`，`skip_reason=branch_not_taken`；这类 skipped 不导致 run 失败。
- 回边触发时：被回指步骤及其下游重新置为 `pending`（保留 attempt 计数与幂等键 attempt 递增），run 级 `iterations` 计数 +1。
- 既有“因前驱失败/跳过（非分支）而 skip”的语义不变：非分支 skipped 仍让 run 失败。
- 无 `decision`/`branches` 的步骤行为与现在完全一致。

## 5. 数据与 API

- `workflow_steps` 新增列：`decision TEXT`、`skip_reason TEXT`、`selected INTEGER NOT NULL DEFAULT 1`、`visits INTEGER NOT NULL DEFAULT 0`（幂等 ALTER TABLE 迁移）。
- `workflow_runs` 新增列：`iterations INTEGER NOT NULL DEFAULT 0`（幂等迁移）。
- run 详情与 run 摘要的 steps 增加：`decision`、`skip_reason`、`visits`。
- OpenAPI：workflow spec step schema 增加新字段；WorkflowRunStep 增加新响应字段；`/v1/tasks/{id}/result` 请求体增加可选 `decision`。
- 审计新增：`workflow_step.decision`、`workflow_step.skipped`（含 reason）；不记录 prompt 正文。

## 6. 官网画布与时间线

- 画布：分支步骤显示 decision 徽标；分支连线用虚线并带条件标签（如 `approve → s3`）；属性面板可编辑 `decision.allowed`、`branches`（条件 + 目标）、`default_goto`、run `max_iterations`。
- 运行时间线：显示每步 decision 与跳转到的步骤；`skipped` 步骤显示原因（branch_not_taken / 前驱失败）。
- 工作流库、运行历史、3 秒轮询等既有行为不变。

## 7. 验收门禁

1. 单测：spec 校验（非法 allowed/操作符/goto 拒绝）、决策上报校验（不在 allowed → 400）、分支选择与优先级、默认分支、`__end__` / `__fail__`、skipped 不导致 run 失败、回边与 `max_iterations`、旧 spec 回归不变。
2. 适配器单测：后缀注入与 `FLEET_DECISION` 解析（含多行、缺失、非法值、超长输出截断）；假 CLI 测试不接真实 Gateway。
3. 真实浏览器 E2E：画布建 approve/reject 两分支 → 保存 → 运行 → 只执行命中分支 → 时间线显示 decision 与 skipped → 刷新后可回看。
4. 全量回归、契约校验、秘密扫描、JS 语法、双副本一致、`git diff --check` 全 PASS。

## 8. 非目标（本轮不做）

- 任意表达式/脚本节点、并行分支合并新语义（沿用既有 join）。
- 跨 run 的决策记忆、人工审批节点（后续可基于 decision 扩展）。
- 动态增删步骤（工作流定义仍在运行前冻结）。
