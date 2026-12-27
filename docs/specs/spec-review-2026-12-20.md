# Agent Fleet 阶段 0 规格评审记录

- 日期：2026-12-20
- 评审者：`agent-fleet-agent`（千智能体组网管家）
- 范围：`SPEC.md`、OpenAPI、AgentCard/Task Schema、架构示例、验收门禁与本地契约检查
- 规格版本：`0.3.0-draft`
- 结论：**阶段 0 门禁已全部 PASS；规格合并完成，待阶段 1 实现。**

## 1. 已修正的契约矛盾

| ID | 问题 | 修订 |
|---|---|---|
| R-01 | API 有取消动作，但 Task 状态机没有取消状态 | 增加 `cancelling` / `cancelled`，明确停止确认后进入终态；`done` 必须带 `result_ref` |
| R-02 | SPEC 要求输入、验收、超时和权限范围，Task/Schema 未全部落实 | `input`、`acceptance`、`budget`、`permission_scope` 改为必填；`budget.time_limit_seconds` 必填 |
| R-03 | 幂等重放响应与请求规范化方式未定义 | 相同 key、相同 RFC 8785 规范化请求返回原任务；不同请求返回 409 |
| R-04 | checkpoint 序号与任务账本序号混用 | 明确 checkpoint 使用任务内独立序号；重复 ID 重放，旧进度不得覆盖新进度 |
| R-05 | 节点回传声称独立鉴权，但 OpenAPI 只有统一 Bearer | 增加草案 `NodeBearer`，checkpoint 接口单独使用节点身份 |
| R-06 | 地图汇总遗漏 `draining` 状态 | 全局与节点汇总均增加 `draining` 计数 |
| R-07 | 架构示例包含 Schema 不接受的字段 | 移除示例 `gateway`，将 `model_policy.allowed` 改为 `allowed_models`，同步状态机 |
| R-08 | AgentCard 哈希覆盖范围与权威字段不清楚 | 明确 RFC 8785 canonicalization、哈希排除字段及控制面权威性；哈希不替代认证/签名 |

## 2. 已关闭的设计决策

业主已于 2026-12-20 22:47 批准 D-01 至 D-08，正式记录见 `docs/decisions/0002-phase1-contract.md`。以下阻塞作为规格设计缺口已关闭；对应运行时验收仍未执行。

| ID | 级别 | 阻塞项 | 影响 | 建议决策 |
|---|---|---|---|---|
| B-01 | P0 | API 没有节点领取/接收任务接口，也没有结果回传接口 | 阶段 1 的 AT-102 无法仅凭现有契约实现 | 确定 push、pull 或两者结合；定义结果引用格式、访问控制与重复提交语义 |
| B-02 | P0 | 取消状态已定义，但节点停止确认接口缺失 | `cancelling → cancelled` 无法可靠完成 | 增加节点取消确认/执行结果事件，并定义超时升级规则 |
| B-03 | P1 | 接管只有申请接口，没有审批决策接口 | 专属任务人工转交与通用任务接管无法闭环 | 定义审批角色、批准/拒绝载荷、fencing 递增与审计事件 |
| B-04 | P1 | AgentCard 版本并发控制、心跳/状态更新接口未定义 | 注册表可能被旧版本覆盖，在线状态缺少权威更新路径 | 明确乐观并发字段、注册 upsert 规则与状态心跳接口 |
| B-05 | P1 | Bearer 签发方、audience、生命周期、角色映射未定 | 无法进入安全 PoC 与越权验收 | 在安全 PoC 中冻结身份模型；节点 token 必须绑定 node_id |
| B-06 | P1 | checkpoint 重复提交响应与冲突细节未完全定义 | 节点重试时无法区分已接受、旧进度与冲突 | 定义 200 重放、409 旧序号/冲突及错误码 |
| B-07 | P2 | `permission_scope` 词汇与授权来源未定义 | 不同节点可能对同一权限名产生不同解释 | 建立受控权限词典，或引用节点本地能力目录并记录版本 |

## 3. 门禁状态

| 门禁 | 当前状态 | 说明 |
|---|---|---|
| AT-001 规格评审 | **PASS** | 业主已确认 D-01 至 D-08；批准记录见 ADR-0002 |
| AT-002 凭据扫描 | **PASS（仅当前快照）** | 工作区与 3 个可达 Git 提交扩展模式扫描通过，并完成当前差异人工审查；未来提交需重新扫描 |
| AT-003 节点边界确认 | **PASS（边界确认）** | 受保护配置域与既有业主审批引用见 `docs/specs/node-boundary-inventory.md`；不是现网配置审计或修改授权 |

## 4. 本地验证证据

执行命令：

```bash
python3 tests/validate_contracts.py
python3 tests/scan_secrets.py
python3 -m py_compile tests/validate_contracts.py tests/scan_secrets.py
git diff --check
```

结果：

- 契约结构、OpenAPI 关键标记、Schema 状态机与工作区高置信秘密扫描：PASS。
- 阶段 1 提案已获业主批准并合并；获批路径、Schema 与状态语义结构检查：PASS。
- 运行事件 D-09/D-10 已获业主批准，见 ADR-0003；AT-112/AT-113 待实现后运行时验证。
- 通用任务不强制 `target.node_id`、专属任务强制节点与智能体绑定：结构检查 PASS。
- 阶段 1 提案的 D-01 至 D-08、行为矩阵与关键操作标记：结构检查 PASS；批准记录见 ADR-0002。
- 工作区及 3 个可达 Git 提交高置信秘密扫描：PASS；未输出任何可疑值。
- Python 语法检查：PASS。
- `git diff --check`：PASS。
- JSON Schema 解析：PASS。
- OpenAPI YAML 解析：PASS（使用环境已有 PyYAML；主契约脚本不依赖第三方包）。

## 5. 下一步

1. 阶段 0 门禁已全部 PASS；保留批准、扫描与边界证据。
2. 派 `embro` 模型子助手按 ADR-0002 进入阶段 1 实现；若模型不可用，先停止并请业主确认。
3. 实现后复跑 AT-101 至 AT-111，并以运行时证据判定 PASS/FAIL；结构检查不能替代运行验收。

本次仅修改本地规格、测试与文档；未执行外部写入、push、部署或节点配置修改。
