# 节点 Token 签发安全 PoC 提案

- 日期：2026-12-21
- 状态：安全 PoC 候选契约，未作为生产契约冻结；不授权连接真实节点
- 关联：SPEC §9、ADR-0002 D-06、阶段 1

## 目标

在上海云本地控制面验证节点凭据的安全签发、节点绑定、audience、短期有效、轮换、吊销和审计。不引入外部 KMS/IdP，不读取或导出真实节点凭据，不修改真实 Gateway。

## 推荐最小设计

1. **不透明 Bearer**：使用 `secrets.token_urlsafe(32)` 生成 256 位随机 Token；SQLite 仅保存 SHA-256 摘要，不明文落盘。相比在本 PoC 自建 JWT 签名链，减少密钥保管与算法误用面。
2. **绑定**：每条记录绑定 `credential_id`、`node_id`、固定 `audience=agent-fleet-control`、`roles=["node"]`、签发者、签发时间、过期时间与吊销时间。
3. **生命周期**：默认 TTL 900 秒，允许 60..604800 秒（7 天）；过期不可恢复。节点自助续期服务端下限 604800 秒（ADR-0007）。轮换事务内吊销旧凭据并签发新凭据，不设默认重叠期。吊销立即生效。
4. **管理接口**：仅 `node-manager` 可签发、轮换、吊销和查看元数据；明文 Token 只在签发/轮换响应中出现一次，永不进入日志、审计、列表、注册表或错误。节点须已存在于 AgentCard 注册表，禁止为任意 `node_id` 签发。
5. **节点认证**：现有环境变量 Token 仅保留为本地测试/兼容路径；新 API 签发的 Token 必须摘要匹配、未吊销、未过期、audience/角色正确且从认证身份推导 `node_id`。节点仍不能访问管理接口。
6. **审计**：签发、轮换、吊销记录 credential_id、node_id、操作者、时间和结果，不记录 Token 或摘要。鉴权失败沿用脱敏错误，不泄露凭据是否存在。
7. **兼容与开关**：现有测试和本地开发行为不得被破坏。新增能力仅作用于新签发的持久化凭据；不自动替换环境变量配置。

## 候选 API

| 方法与路径 | 角色 | 行为 |
|---|---|---|
| `POST /v1/nodes/{node_id}/credentials` | node-manager | 签发一次性返回的短期节点 Token |
| `GET /v1/nodes/{node_id}/credentials` | node-manager | 仅列出脱敏元数据，不含 Token/摘要 |
| `POST /v1/node/credentials/{credential_id}/rotate` | node-manager | 原子吊销旧凭据并返回新凭据 |
| `POST /v1/node/credentials/{credential_id}/revoke` | node-manager | 立即吊销，重复吊销幂等 |

签发/轮换请求只接受可选的 `ttl_seconds`；吊销请求必须为空 body 或空 JSON object，任何字段返回 400 且不产生副作用。`node_id` 从认证身份与已注册节点校验，不接受请求体自报角色/audience/操作者。响应字段：`credential_id`、`node_id`、`audience`、`roles`、`expires_at`、`token_type`、`token`（仅签发/轮换）。

## 验收检查

- 默认 TTL 与 TTL 边界、非法 node_id、未注册节点拒绝。
- 明文只出现一次；数据库、列表、审计、日志、异常无明文/摘要。
- audience 错误、角色错误、错误节点、过期、吊销、轮换后旧 Token 全部拒绝。
- 节点 Token 可完成现有 claim/状态/回传流程，但不能调用任务创建、AgentCard 注册、凭据管理或审计接口。
- 吊销/轮换并发与重复请求安全，重启后凭据状态保持。
- 全套现有测试不回归，秘密扫描通过。

## 明确不包含

真实 KMS/HSM、OAuth/OIDC、节点自动入网、Token 推送、真实双节点执行、生产密钥轮换窗口、外部推送或部署。真实节点接入仍需另行授权与 AT-101/102/103 证据。

## 实现与实测证据（2026-12-21，本地 PoC）

状态仍为：**安全 PoC 候选契约，未作为生产契约冻结**；未连接真实节点，未修改真实 Gateway/Nginx/systemd/配置，未 push/部署，未写入任何真实凭据。

已实现（本地控制面，`src/agent_fleet/store.py` / `app.py`）：

- `node_credentials` SQLite 表（沿现有初始化方式以 `CREATE TABLE IF NOT EXISTS` 迁移）：只存 `token_hash`（SHA-256 摘要），绑定 `credential_id`、`node_id`、固定 `audience=agent-fleet-control`、`roles=["node"]`、`issued_by`、`issued_at`、`expires_at`、`revoked_at`。明文 Token 仅经 `secrets.token_urlsafe(32)` 生成、仅在签发/轮换响应出现一次，绝不落盘/入日志/入审计/入列表。
- 管理 API（仅 `node-manager`）：`POST /v1/nodes/{node_id}/credentials`（节点须已在 AgentCard 注册表，否则 404；可选 `ttl_seconds`，默认 900，允许 60..604800（节点自助续期服务端下限 604800））、`GET /v1/nodes/{node_id}/credentials`（仅脱敏元数据）、`POST /v1/node/credentials/{credential_id}/rotate`（事务内吊销旧凭据并签发新凭据；已吊销/已过期旧凭据返回 409）、`POST /v1/node/credentials/{credential_id}/revoke`（立即吊销，重复幂等；仅接受空 body 或 `{}`，额外字段 400 且无副作用）。
- 节点认证：`Handler._node()` 先查保留的环境变量 `AGENT_FLEET_NODE_TOKENS` 兼容路径，未命中时查持久化凭据（摘要常量时间比较、未吊销、未过期、audience 与 roles 精确匹配），并从认证身份推导 `node_id`。新 Token 可完成 claim、状态轮询、running/checkpoint/result 等现有节点流程；对任务创建、AgentCard 注册、凭据管理、审计等控制面接口返回 401（节点无控制面角色）。
- 审计：签发/轮换/吊销写入 `node_credential.issued/rotated/revoked` 事件（credential_id、node_id、actor、时间、结果），不含 Token 或摘要；鉴权失败沿用现有脱敏 401。
- OpenAPI 已加入上述四条路径与 PoC 候选 Schema，并明确标注 “[PoC candidate, not frozen]”，不是已批准的生产契约。

实测证据（本地临时 SQLite/HTTP，`tests/test_node_credentials.py`）：

- 默认 TTL 900 与边界 60/604800、非法 TTL、额外字段（含自报 roles/audience/actor/node_id）、未注册节点 404、仅 node-manager 可签发。
- 明文只出现一次；数据库无明文（仅摘要）、列表与审计/日志无明文与摘要。
- 错误 audience/roles、过期、吊销、轮换后旧 Token、节点绑定错误全部拒绝；重复吊销幂等；重启后凭据与吊销状态保持。
- 角色隔离：节点 Token 不能派单/注册/管理凭据/读审计。
- 新 Token 完整往返：claim → 状态心跳 → running → checkpoint → result（done）。
- 现有环境变量节点 Token 路径仍可用。

验证命令与结果（2026-12-21）：

- `python3 -W error::ResourceWarning -m unittest discover -s tests -v` → Ran 100 tests, OK（含 20 项凭据测试，无回归；含独立复核后补充的吊销空请求体回归测试）。
- `python3 tests/validate_contracts.py` → PASS。
- `python3 tests/scan_secrets.py` → PASS。
- `git diff --check` → 无输出（exit 0）。

未验证项：真实 KMS/HSM、真实节点/双节点执行、TLS/Tailscale 身份、生产轮换窗口与重叠期、并发吊销/轮换压力、Token 推送与节点侧保管、生产部署。新签发接口默认不自动替换环境变量配置；启用方式与限制见 `docs/implementation/node-credentials.md`。
