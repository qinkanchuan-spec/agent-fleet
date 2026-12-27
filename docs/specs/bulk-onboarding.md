# 批量节点入网规格

- 状态：DRAFT
- 日期：2026-12-21
- 适用范围：上海云控制面、管理后台、节点入网工具

## 1. 目标

支持一次提交多个节点，批量签发 OpenClaw Gateway 的短期 join-code，生成或投递节点入网命令，并跟踪每个节点的入网状态。当前服务约 30 个逻辑智能体，远期约 300 个；节点数量与智能体数量解耦。

本规格不改变节点本地 Gateway、智能体、记忆、技能、工作区、渠道和凭证的独立性。

## 2. 安全边界

- join-url 是短期 bearer 凭证，只允许在签发响应中出现一次。
- join-url、Gateway token、设备 token、密码、私钥不得写入数据库、审计、日志、前端持久存储、Git 或聊天。
- 控制面调用 `openclaw devices join-code --json` 时必须使用固定 argv、`shell=False` 和超时；不得拼接 shell 命令。
- 批量请求必须鉴权并限流；只有 node-manager/operator 角色可签发。
- Tailscale Drop 生成的脚本本地权限必须为 `0600`（Windows 等价私有 ACL），投递后立即删除临时文件。
- 未使用凭证不提供“撤销”承诺，除非 Gateway 提供对应能力；实现必须返回 `unsupported`，不得伪造已撤销。

## 3. 数据模型

批量记录只存非敏感元数据：

- `batch_id`
- `requested_by`
- `created_at`
- `status`
- `total` / `issued` / `delivered` / `connected` / `failed` / `expired`

每个节点记录：

- `enrollment_id`
- `batch_id`
- `display_name`
- `node_id`（签发时未知可为空，连接后回填）
- `transport`（`manual` / `tailscale_drop` / `ssh` / `external`）
- `status`（`pending` / `issued` / `delivered` / `connected` / `failed` / `expired`）
- `failure_code` / `failure_message`（必须脱敏）
- `issued_at` / `expires_at`
- `connected_at`

禁止字段：`join_url`、`command`、`token`、`password`、`private_key`。

## 4. API

### 4.1 创建批量入网

`POST /v1/onboarding/batches`

请求示例：

```json
{
  "transport": "tailscale_drop",
  "nodes": [
    {"display_name":"Node-B","target":"100.64.0.128:"},
    {"display_name":"Build-Node-03","target":"100.64.0.130:"}
  ]
}
```

响应只返回一次敏感命令：

```json
{
  "batch_id":"ob_...",
  "status":"issued",
  "items":[
    {
      "enrollment_id":"oe_...",
      "display_name":"Node-B",
      "status":"issued",
      "expires_at":"2026-12-21T14:00:00Z",
      "command":"openclaw connect <one-time-url> --service --session-host --display-name Node-B",
      "secret_once":true
    }
  ]
}
```

约束：

- 任一节点签发失败不得导致整批失败；返回逐项结果。
- 同一批次重试不得重复签发已 `connected` 的节点。
- 响应不得写入访问日志或审计正文。

### 4.2 查询批次

`GET /v1/onboarding/batches/{batch_id}`

只返回元数据和状态，不返回命令或 join-url。

### 4.3 重试失败项

`POST /v1/onboarding/batches/{batch_id}/retry`

仅允许 `failed` / `expired` 项重新签发；已签发未过期的项返回冲突，不重复消耗凭证。

### 4.4 状态回报

`POST /v1/onboarding/batches/{batch_id}/items/{enrollment_id}/status`

仅允许对应节点或 node-manager 上报 `delivered` / `connected` / `failed` / `expired`。`connected` 必须通过 Gateway 节点状态交叉验证，不能只信任上报。

## 5. 交付通道

### 5.1 manual

返回一次性命令，由操作员复制到目标节点执行。

### 5.2 tailscale_drop

控制面所在主机批量生成 `.cmd` / `.ps1`，通过 Tailscale Drop 投递。投递前使用私有临时文件，投递后删除。接收端必须使用 `--wait --verbose --conflict overwrite` 并确认文件写入。

### 5.3 ssh

仅在已有 SSH 配置管理通道时启用；不得内置或保存密码。命令执行必须使用固定 argv 和主机密钥校验。

### 5.4 external

返回一次性命令，由既有配置管理系统下发。

## 6. 状态机

```text
pending -> issued -> delivered -> connected
              |          |
              +----------+-> failed
              +-----------> expired
```

- `failed` / `expired` 可通过 retry 回到 `pending`。
- `connected` 为终态。
- 状态变化必须记录脱敏审计事件。

## 7. 验收门禁

- AT-BO-01：批量签发 2 个以上节点，部分失败时返回逐项结果。
- AT-BO-02：join-url/command 不出现在数据库、审计、日志、Git 和前端持久存储。
- AT-BO-03：重试只处理 failed/expired，不重复签发 connected/issued。
- AT-BO-04：命令注入尝试被拒绝或按字面量处理。
- AT-BO-05：Tailscale Drop 临时文件权限正确且投递后删除。
- AT-BO-06：真实节点通过 join-code 一次完成设备与 command-surface 批准，无需人工两级批准。
- AT-BO-07：断网、超时、过期和重复执行有明确状态与错误码。
- AT-BO-08：批量入网后节点在 Gateway `nodes status` 中为 `connected=true`、`approvalState=approved`。
