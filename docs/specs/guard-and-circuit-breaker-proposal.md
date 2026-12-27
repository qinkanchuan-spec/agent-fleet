# 安全守门与熔断提案（Guard / Circuit Breaker）

- 日期：2026-12-25
- 状态：业主提出需求，待确认后随 ADR-0011 阶段 2 一起实现
- 关联：ADR-0011（消息总线与动态任务）、ADR-0007/0008（适配器与状态）

## 1. 结论

守门与熔断应放在**上海云控制面**（Hub），不是各节点自己的 Gateway：控制面持有唯一注册表、任务账本、消息与审计，规则集中、可审计、可人工恢复；节点适配器只执行控制面下发的“暂停/取消/隔离”指令，节点本地 Gateway 与工作区不被改动。

## 2. 观察面（控制面已有的数据）

- 任务/步骤：running 时长、attempt/重试次数、checkpoint 摘要、result_ref、acceptance 结果、run deadline、run iterations。
- 消息与提议：kind、action、频率、大小、目标步骤、是否越权、正文敏感模式。
- 节点/智能体：adapter_last_seen、adapter_stale、node_connection、availability。
- 审计事件流：workflow.*、task.*、agent_message.*、workflow_change.*。

## 3. 规则与熔断级别

| 级别 | 触发（示例） | 动作 |
| --- | --- | --- |
| L1 拒绝 | 越权提议（不在 allowed_actions / 改已开始步骤 / 跨节点重派）、消息超上限、敏感模式命中 | 拒绝该消息/提议，写审计 `guard.rejected`，run 继续 |
| L2 熔断 run | 单 run 消息 >20 或往返 >6 或变更 >5；步骤连续失败 ≥3；run 超时；验收关键词不符；循环超 max_iterations | 取消活动任务，run 置 `paused` 或 `failed`（按规则），审计 `guard.tripped`；需 approver `POST /v1/workflow-runs/{id}/resume` 恢复 |
| L3 隔离节点/智能体 | 适配器 stale 且节点失联超阈值；节点连续认证失败；同一智能体短时间多次触发 L1/L2 | 节点/智能体置 `draining`/`quarantined`，停止认领新任务，审计 `guard.quarantined`；需 approver `POST /v1/agents/{id}/release` 解除 |

- 规则阈值放在控制面配置（默认值见上），审计带原因码（`rule`、`run_id`、`step_id`、`message_id`、`node_id`）。
- 默认开启：上限、越权、敏感模式、超时、连续失败。
- 默认关闭（标“待验证”）：基于 acceptance 的语义/关键词判定；不引入外部 LLM 评审作为默认门禁。

## 4. 敏感模式与隐私

- 对消息正文、提议 payload、步骤 summary 做高置信 secret 模式检测（复用 `tests/scan_secrets.py` 的规则集）；命中即 L1 拒绝并审计，不把命中内容写入审计或日志。
- 审计只记元数据（id、from、to、rule、结果、大小），不记正文与 prompt。

## 5. 恢复与人工审批

- `POST /v1/workflow-runs/{id}/resume`（approver 角色）：把 paused run 恢复为 running；若因熔断取消过任务，恢复后按幂等键重新派发（attempt 递增）。
- `POST /v1/agents/{id}/release`（approver）：解除 quarantined/draining。
- 恢复/解除写审计 `guard.resumed` / `guard.released`；`request_reassign` 审批也走同一 approver 入口。

## 6. 官网

- 时间线/审计页显示 `guard.*` 事件与原因码；run 状态增加 `paused` 展示与“恢复”按钮（approver 可见）。
- 被隔离的节点/智能体在地图与列表显示“已隔离”，不显示为普通离线。

## 7. 验收

1. 单测：各规则触发与不触发、级别对应动作、恢复/解除、审计字段、敏感模式不落正文。
2. 故障演练（隔离环境）：模拟节点失联 → 适配器 stale → 隔离；模拟越权提议 → 拒绝；模拟连续失败 → 熔断 → approver 恢复。
3. 真实浏览器 E2E：触发 L1/L2 → 时间线显示 guard 事件与原因 → approver 恢复 → 继续运行。
4. 全量回归、契约、秘密扫描、JS 语法、双副本一致、diff 检查 PASS。

## 8. 非目标

- 不在节点侧做独立守门（避免绕过控制面审计）。
- 不做自动“放行”或自动改 prompt；熔断后必须人工确认恢复。

## 9. 与项目开发 SPEC/QA 六阶段流程对齐（参考Hub 笔记 #1639 / #1604 / #1629）

Hub 的工程治理沉淀（SPEC + QA 一体化，笔记 #1639；发版总闸六道闸 #1604；守门闸门体系 #1629）给出六阶段硬出口与机械门禁。Agent Fleet 的 guard 对“项目开发类”任务应复用同一套口径，而不是只看超时与消息上限：

| 阶段 | 硬出口（guard 检查） | 不满足时 |
| --- | --- | --- |
| 1 可视化 | 业主确认的功能概况/需求分析证据存在 | L2 熔断，不允许进入下一阶段 |
| 2 SPEC | FR/NFR、Scenario、不变量、接口清单、验收标准可断言；`spec-confirmed` | L2 熔断 |
| 3 ARCH | 模块/表归属、事务边界、部署档位、故障模式确认 | L2 熔断 |
| 4 SPRINT | 写域（files.md）不越界；迁移号认领；代码落点对应 SPEC | 越界 → L1 拒绝；缺件 → L2 |
| 5 TEST | 单测/契约/真实浏览器/并发/故障/恢复证据齐全，失败项清零 | L2 熔断，`deliver_ready` 不得推进 |
| 6 DELIVER | 制品身份、发布台账、快照、回滚、只读回执；证据 SHA256 | L2 熔断，不得 `released` |

落地约定：

- 步骤可声明 `stage`（1..6）与 `requires_evidence`（证据路径/哈希清单）；guard 在步骤成功与阶段推进时校验证据存在且哈希匹配，缺失即 `guard.tripped`（rule=`stage_evidence_missing`）。
- 状态机：`draft → spec_confirmed → arch_approved → implementing → testing → auditing → deliver_ready → released → verified`；任一推进必须带对应产物，缺产物不推进（不伪造 `verified`）。
- 门自己要有门：控制面 guard 规则与扫描器需提供自检样本（坏样本必须 FAIL、合法样本必须 PASS），并在审计里记录规则版本。
- 证据根约定：`AGENT_FLEET_EVIDENCE_ROOT` 指向仓库根，`requires_evidence[].path` 写 `changes/<change-id>/evidence/<artifact>`；与 Hub `check-spec` 的证据目录一致。
- 证据链只记路径与 SHA256，不把凭据/客户数据写入审计；未执行/无法执行/证据丢失分别记 `NOT_RUN / BLOCKED / INVALID`，不合并成 PASS。
- 2026-12-25 已通过node-a节点只读克隆Hub `project-stability-starter.git`（main HEAD `2370046629fc291a909a057ed08b15ab3c1d5a59`），核对 `spec_acceptance.json`（profile `mandatory-spec-acceptance-1.0`）、`tools/spec_acceptance_gate.py`（`validate`/`selftest`/`check-spec`/`check-release`）、`docs/qa/SPEC_ACCEPTANCE_GATES.md`、`docs/release/evidence_gate.md`、`docs/collaboration/{write_domains,migration_numbers,ledger,domain_registry}.md` 与 `templates/changes/*`。Agent Fleet 已按原文件哈希继承上述框架（`spec_acceptance.json`、`tools/spec_acceptance_gate.py`、`templates/changes/`、`docs/governance/`、`docs/collaboration/`），并以 `changes/AF-2026-1225-governance-spec-acceptance/` 作为首个变更单；`tests/test_governance_gate.py` 验证门禁与 guard 证据路径约定。上海云仍无 Hub SSH 私钥，无法直接推拉；Hub 裸仓完整账本未逐条核对，发布仍以 Hub 干净环境复现为准。
