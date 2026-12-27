# ADR-0007：节点凭证 TTL 上限提升与适配器 401 自愈（2026-12-25）

- 状态：已实施
- 背景：节点凭证 TTL 上限为 3600 秒、适配器每 1800 秒续期一次。节点关机/睡眠超过 1 小时后旧凭证过期，适配器启动拿到 401 即退出（systemd/计划任务每 5 秒重启一次，持续 401 循环）。2026-12-24 夜间node-a与node-c两节点因此停摆：网关 `connected=true`，但适配器死亡，`liusheng-main` 任务停在 `pending`、地图不点亮，且全景看不出“网关在线但适配器离线”。

## 决策

1. **凭证 TTL**：`MAX_CREDENTIAL_TTL` 提升到 604800 秒（7 天）；`MIN=60`、`DEFAULT=900` 不变。新签发允许 60..604800。
2. **自助续期下限**：`refresh_node_credential()` 对节点自助续期取 `max(请求值, NODE_CREDENTIAL_REFRESH_MIN_TTL=604800)`。兼容尚未升级的旧适配器（仍传 3600），下一次 30 分钟续期即拿到 7 天凭证，可跨夜关机/睡眠。
3. **适配器 401 自愈**：刷新/同步遇 401/403 不再永久退出；进入 30s 起、指数退避到 300s 的重试，每轮重读 token 文件，内容变化则切换 client token；恢复后写脱敏 `auth_recovered` 日志。显式 `stop()` 仍退出；`--once` 保持非零退出。状态线程在启动鉴权失败时也启动，由 reporter 自行退避重试，避免恢复后不点亮。
4. **全景可见性**：`/v1/map/summary` 每节点新增 `adapter_last_seen`（agents `status_observed_at` 与节点自助续期 `issued_at` 最大值）、`adapter_stale`（空或早于 900 秒）、`credential_expires_at`（未吊销凭证最大到期时间）。前端节点卡片/详情显示“适配器心跳”与“适配器离线/凭证可能过期”警示。
5. **看门狗**：`agent_fleet.watchdog` 支持 `--adapter-db` / `$AGENT_FLEET_DB`；网关 `connected` 且 `adapter_stale` 时每个 episode 发一次 `adapter_silent`，恢复发 `adapter_recovered`（payload 仅节点标识与时间，不含凭证）。

## 边界与风险

- 7 天是“容忍停机”的上限，不是实时活性；凭证仍 30 分钟轮换、可立即吊销、库中只存 SHA-256 摘要。
- 凭证泄露窗口在节点长期失联时扩大到最长 7 天；需要更短窗口时可调低 `NODE_CREDENTIAL_REFRESH_MIN_TTL` 或吊销凭证。
- 看门狗默认不读 DB；启用需要提供 `AGENT_FLEET_DB` 且 systemd 单元允许读取该路径（当前预览库在 `/tmp`，已移除 `PrivateTmp=true` 并记录在服务注释中）。
- 本次未改变节点 OpenClaw Gateway、智能体、渠道、工作区或原有凭据。
