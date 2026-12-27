# ADR-0012：控制面安全守门与熔断（Guard）

- 状态：已批准并已实现（本地 2026-12-25，未 push；浏览器实测 L1/L2 通过，L3 仅单测）
- 提案：`docs/specs/guard-and-circuit-breaker-proposal.md`
- 关联：ADR-0011、ADR-0007、ADR-0008

## 决策

1. 守门与熔断放在上海云控制面，节点适配器只执行控制面指令（暂停/取消/隔离），不改节点 Gateway 与工作区。
2. 三级动作：L1 拒绝（越权提议、超上限、敏感模式）→ 写审计、run 继续；L2 熔断 run（循环/超时/连续失败/验收不符）→ 取消活动任务、run `paused` 或 `failed`，需 approver 恢复；L3 隔离节点/智能体（适配器 stale 失联、连续认证失败、反复触发 L1/L2）→ `draining`/`quarantined`，需 approver 解除。
3. 默认开启确定性规则（上限、越权、敏感模式、超时、连续失败）；语义/LLM 评审默认关闭并标“待验证”。
4. 审计只记元数据与原因码，不记正文/prompt；恢复/解除写审计。
5. 官网显示 guard 事件、paused 状态与恢复按钮（approver 角色）；隔离节点/智能体在地图单独标识。

## 补充（2026-12-25）：对齐项目开发 SPEC/QA 六阶段

6. 项目开发类步骤可声明 `stage`（1..6）与 `requires_evidence`；guard 按六阶段硬出口校验证据（存在 + SHA256 匹配），缺件不推进并 L2 熔断（rule=`stage_evidence_missing`）。
7. 阶段状态机沿用 Hub 笔记 #1639：`draft → spec_confirmed → arch_approved → implementing → testing → auditing → deliver_ready → released → verified`；缺产物不得推进，不伪造 `verified`。
8. 参考来源：AI Notes #1639（SPEC+QA 一体化）、#1604（发版总闸六道闸）、#1629（守门闸门体系）；因Hub 节点当前离线、上海云无 gitdev 私钥，尚未拉取 `project-stability-starter.git` 裸仓账本逐条对齐（标“待验证”，待 Hub 恢复后补）。
