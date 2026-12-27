# Agent Fleet 验收门禁

状态：SPEC_DRAFT。阶段 0 已 PASS；阶段 1 已有本地测试证据，但 AT-101/102/103 仍须在真实双节点执行，未满足对应环境与证据要求前不得标记生产验收 PASS。

本地验证（2026-12-21）：`python3 -W error::ResourceWarning -m unittest discover -s tests -v` 为 100/100 PASS，契约校验与秘密扫描 PASS。其中 Gateway executor 的 23 项安全测试全部使用临时假 CLI，节点 Token 的 20 项安全测试仅使用本地 SQLite/HTTP；两者均不能替代真实 Gateway 接受、取消、断连与双节点运行证据。

## 阶段 0：规格与边界

| ID | 测试 | 通过标准 | 证据 |
|---|---|---|---|
| AT-001 | 规格评审 | 架构、API、Schema、状态机与安全边界经业主确认 | `docs/specs/spec-review-2026-12-20.md`、`docs/decisions/0002-phase1-contract.md`；业主已确认 D-01 至 D-08，PASS |
| AT-002 | 凭据扫描 | 代码、文档、Git 历史无 token/密码/私钥 | `tests/scan_secrets.py`：当前工作区与 3 个可达提交扩展模式扫描 + 人工审查，PASS（仅当前快照） |
| AT-003 | 节点边界确认 | 明确不改节点 Gateway、记忆、渠道和本地能力 | `docs/specs/node-boundary-inventory.md`；边界确认 PASS，不是现网配置审计或修改授权 |

## 阶段 1：双节点薄切片

| ID | 测试 | 通过标准 | 证据 |
|---|---|---|---|
| AT-101 | 独立运行 | 未接入舰队时节点本地 Gateway 与智能体正常 | 前后健康检查 |
| AT-102 | 任务往返 | 上海云派单到节点，节点完成并回传结果 | 任务事件流水 |
| AT-103 | checkpoint | 长任务中途提交 checkpoint，控制面可查询 | 节点落盘与账本记录 |
| AT-104 | 幂等创建 | 相同 idempotency_key 重复提交不创建重复任务 | API 响应与账本 |
| AT-105 | 幂等冲突 | 相同 key、不同 payload 返回 409 | API 响应 |
| AT-106 | 节点领取与租约 | token 节点与请求节点一致；领取事务性写 lease 并递增 fencing | API 响应、租约与审计流水 |
| AT-107 | 结果幂等 | 相同 result_ref 重放返回原任务；不同 result_ref 返回 409 | API 响应与账本 |
| AT-108 | 取消确认 | 未确认不进入 cancelled；停止确认后进入 cancelled；无法停止触发人工告警 | 取消、确认与告警流水 |
| AT-109 | 注册乐观锁 | 过期 If-Match 返回 409；心跳不覆盖卡片配置 | API 响应与卡片版本记录 |
| AT-110 | 权限目录 | 未知 permission_scope 拒绝创建；Task 记录权限目录版本 | API 响应与任务快照 |
| AT-111 | checkpoint 重放 | 重复 ID 返回 200 + replayed；旧序号/冲突返回明确 409 | API 响应与审计流水 |
| AT-112 | 开始执行 | leased→running；checkpointed→running；重复开始幂等；过期 fencing 拒绝 | API 响应与审计流水 |
| AT-113 | 失败回传 | 结构化错误进入 failed；相同错误重放幂等；不同错误 409 | API 响应与账本 |
| AT-114 | 节点取消轮询 | 当前租约节点可读 cancelling；其他节点 404；过期 fencing 409；ack 后 cancelled | API 响应、轮询与审计流水 |

## 阶段 2：断网、重启与接管

| ID | 测试 | 通过标准 | 证据 |
|---|---|---|---|
| AT-201 | Tailscale 断连 | 任务不丢，恢复后双端对账并续传 | 断网前后事件 |
| AT-202 | 节点重启 | 从最近 checkpoint 恢复，未落盘状态按约定处理 | 重启演练记录 |
| AT-203 | 过期 fencing | 旧执行者迟到回写被拒绝 | 控制面响应与审计 |
| AT-204 | 重复副作用 | 重复投递不产生重复有效副作用 | 业务去重证据 |
| AT-205 | 专属任务 | 节点长期离线时任务冻结，不静默迁移 | 路由与审计记录 |
| AT-206 | 通用任务 | lease 过期后可由其他健康节点接管重跑 | 接管事件流水 |
| AT-207 | 死信告警 | 超限重试进入死信并产生可去重告警 | 告警记录 |
| AT-208 | 接管审批 | 通用任务可获批跨健康节点；专属任务跨节点被拒；批准后 fencing 递增 | 审批、拒绝与租约事件 |

## 阶段 3：官网地图与 50 智能体

| ID | 测试 | 通过标准 | 证据 |
|---|---|---|---|
| AT-301 | 地图一致 | 官网聚合数据与上海云注册表一致，无第二数据源 | API 对比 |
| AT-302 | 权限 | 查看、派单、接管、管理角色隔离 | 越权测试 |
| AT-303 | 官网故障 | 官网不可用时控制面账本与节点执行继续 | 故障演练 |
| AT-304 | 无模型心跳 | 健康检查与状态上报零 LLM 调用 | 调用日志 |
| AT-305 | 预算护栏 | 超预算任务按约定降级、挂起或告警 | 任务与告警记录 |
| AT-306 | 秘密不泄露 | 前端、API、日志、审计无凭证明文 | 扫描与人工检查 |
| AT-307 | 玻璃拟态与动感 3D 地图验收 | 业主确认高颜值、科技感、Glassmorphism 玻璃拟态界面与可交互动感 3D 地图；支持节点聚合、任务链路、状态变化、视角过渡和点击详情；地图数据与控制面一致；`embro` 子助手实施记录可追溯 | 截图/录屏、API 对比、交互检查、业主评审与模型执行记录 |

## 阶段 4：约 300 逻辑注册

| ID | 测试 | 通过标准 | 证据 |
|---|---|---|---|
| AT-401 | 注册压测 | 约 300 AgentCard 可注册、索引、分页查询 | 压测报告 |
| AT-402 | 发现延迟 | 达成评审确认的 P50/P95/P99 目标 | 延迟分布 |
| AT-403 | 并发容量 | 达成评审确认的稳态并发与 worker 池上限 | 容量报告 |
| AT-404 | 全故障矩阵 | 断网、重启、关机、云分区、重复回写逐项通过 | 演练报告 |
| AT-405 | 审计回放 | 任一任务可回放全部状态迁移与操作者 | 回放记录 |
| AT-406 | 备份恢复 | 控制面账本与节点 checkpoint 按 RPO/RTO 恢复 | 恢复演练 |

## 阶段 1.5：批量节点入网（bulk onboarding）

规格见 `docs/specs/bulk-onboarding.md`。规模口径：当前约 30 个逻辑智能体，远期约 300 个（节点与智能体数量解耦；批量单次上限 100 个节点）。以下本地证据来自 `tests/test_bulk_onboarding.py`（假签发器/假 CLI/假 tailscale，仅本地 SQLite/HTTP），不得替代 AT-BO-06/08 的真实节点证据。

| ID | 测试 | 通过标准 | 证据 |
|---|---|---|---|
| AT-BO-01 | 批量部分失败 | 一次提交 ≥2 节点，其一签发失败时其余仍返回一次性命令，逐项状态/失败码正确，整批 `partial` | `test_partial_failure_returns_per_item_results`（本地假签发器） |
| AT-BO-02 | 秘密只出现一次 | join-url/command 仅在 create/retry 响应出现（`secret_once=true`）；GET/list、数据库、审计、日志与前端持久存储均不得出现 | `test_secret_not_in_db_or_audit`、`test_get_batch_never_returns_secret`、`test_list_batches_redacted` |
| AT-BO-03 | 重试范围 | retry 仅处理 failed/expired；issued/delivered/connected 不重复签发 | `test_retry_only_failed_and_expired`、`test_retry_never_remints_connected` |
| AT-BO-04 | 命令注入防护 | display_name 含 shell 元字符被拒；CLI 使用固定 argv + `shell=False` + 超时；子进程环境剥离 `AGENT_FLEET_*` | `test_validation_limits`、`test_fixed_argv_and_secret_passthrough` |
| AT-BO-05 | Tailscale Drop 投递 | 临时脚本 0600，固定 argv（`file cp --verbose --update-interval 0 --name <unique-file> <tmp> <target>`），投递后（含失败路径）删除；目标名校验拒绝注入 | `TestOpsDelivery`（假 tailscale 二进制捕获 argv/模式/内容） |
| AT-BO-06 | 真实节点一次完成入网 | 真实节点经 join-code 一次完成设备与 command-surface 批准，无人工两级批准 | PASS（2026-12-21）：node-b `Node-B` 经批量签发与 Tailscale Drop 入网，Gateway 自动批准设备与 command surface；后台服务修复后稳定在线 |
| AT-BO-07 | 超时/过期/重复 | CLI 超时、过期懒迁移、重复状态回报均有明确状态与错误码；未配置签发器 fail-closed | `test_timeout_is_sanitized`、`test_issuer_not_configured_fails_closed_per_item`、`test_delivered_then_connected_requires_verification` |
| AT-BO-08 | Gateway 连接交叉验证 | `connected` 必须由 Gateway `nodes status`（connected=true、approvalState=approved）确认；未经验证的上报返回 409 `connected_unverified`，不予伪造 | PASS（2026-12-21）：`test_delivered_then_connected_requires_verification`、`test_nodes_status_matcher`；真实 Gateway 复核node-a与node-b均为 `connected=true`、`approvalState=approved`、版本 `2026.12.16` |
| AT-BO-09 | 撤销诚实性 | 未使用入网码无撤销接口时返回 `unsupported`，不伪造成已撤销；过期后状态为 expired | `test_revoke_is_unsupported_not_forged` |
| AT-BO-10 | 权限隔离 | 仅 node-manager 可签发/重试/撤销；查看需控制面角色；节点令牌不得调用管理接口 | `test_create_requires_node_manager`、`test_status_requires_auth` |

## 阶段 1.6：节点在线状态真实性（Gateway 实时校准）

规格见 ADR-0005（`docs/decisions/0005-runtime-node-availability.md`）。背景：node-c机 Gateway 已 `connected=false` 而控制面 AgentCard 仍 `status=online`、官网无定时刷新、地图按静态卡片计数、claim 不校验实时连接。

| ID | 测试 | 通过标准 | 证据 |
|---|---|---|---|
| AT-NA-01 | disconnected 校准 | 节点 `connected=false` 时其 `online/busy` 卡片保留逻辑 `status`，但 `availability=offline`；地图与每节点 counts 按 availability | `tests/test_node_availability.py`（假探针） |
| AT-NA-02 | unknown 不伪装在线 | 探针失败/无匹配时 `node_connection=unknown`、`availability=unknown`，地图不计为在线 | `tests/test_node_availability.py` |
| AT-NA-03 | 缓存与失败 | 探针结果短缓存（约 5 秒，带 `observed_at`/来源 gateway）；缓存过期后失败返回 unknown，不沿用陈旧在线 | `tests/test_node_availability.py`（假 runner/假时钟） |
| AT-NA-04 | 前端刷新 | 至少每 15 秒静默刷新真实数据；页面隐藏暂停、恢复即刷；stale generation 不覆盖新响应；离线灰色/未知警示色并显示最后校准时间 | `tests/test_node_availability.py`（静态契约 + load-generation 行为） |
| AT-NA-05 | 派工门禁 | 配置探针时，创建 dedicated 到离线/未知节点返回 409 `node_unavailable` 且不建任务；claim 再次校验并拒绝离线/未知 | `tests/test_node_availability.py` |
| AT-NA-06 | dedicated 不迁移 | 节点离线不触发 dedicated 静默跨节点迁移；generic claim 亦不绕过在线校验 | `tests/test_node_availability.py` + 既有 dedicated 门禁测试 |
| AT-NA-07 | 真实探针验收（node-c） | 生产预览服务配置 `AGENT_FLEET_OPENCLAW_BIN` 后实际查询：node-c节点 `connected=false` 时其卡片 availability=offline 且 dedicated 创建被拒（本轮本地实测记录见交付报告，未部署变更） | 本地预览服务实测（脱敏） |


## 判定规则

- 只有留下可复现证据的测试才能标记 PASS。
- FAIL 必须登记缺陷、影响与修复期限。
- WARN 必须记录风险接受人；安全红线不得接受。
- 约 300 注册成功不等于约 300 并发执行成功。
