# ADR-0005：节点在线状态以 Gateway 实时连接校准

- 日期：2026-12-21
- 状态：接受，待实现与真实环境验收
- 触发：2026-12-21 19:36:12 node-c Gateway 已报告 `connected=false`，官网仍依据静态 AgentCard `status=online` 显示在线；控制面无心跳过期与创建/领取任务的实时门禁。

## 决策

1. AgentCard 的 `status` 是节点申报的逻辑状态，不等于节点此刻可达。
2. 控制面通过固定 argv 的只读探针查询 Gateway 节点状态，探针结果短缓存并携带观测时间。
3. 每个 AgentCard 返回逻辑 `status` 与有效 `availability`；节点汇总同时返回 `node_connection` 与 `node_observed_at`。
4. 有效状态规则：
   - Gateway `connected=true` 且已批准：保留卡片逻辑状态。
   - Gateway `connected=false`：`online`/`busy` 的有效 availability 为 `offline`。
   - 探针失败、超时、无匹配或状态过期：`availability=unknown`，不得显示绿色在线或沿用旧缓存。
5. 地图统计与节点统计按有效 availability 计算；未知使用警示色，最后校准时间可查。
6. 前端定时静默刷新真实数据；页面隐藏时暂停，恢复即刷；已有 generation 防旧响应覆盖新状态。
7. 配置探针时，向明确离线/未知节点创建 dedicated 任务返回 409 `node_unavailable`；claim 再次校验，避免创建后节点关机仍可领取。
8. dedicated 任务不得因节点离线而静默迁移；generic 任务也不绕过在线校验。

## 理由

- 单一权威来源仍是上海云注册表与任务账本；Gateway 只提供节点连接事实，不形成第二套 AgentCard 注册表。
- 静态卡片适合表达智能体逻辑状态，但缺少时间维度，不能独立承担调度可用性判断。
- 创建与 claim 双门禁覆盖“派工前已关机”和“派工后、领取前关机”两个窗口。
- 失败转未知比失败沿用旧在线更安全，也不会把网络/CLI 故障误报成节点已关机。

## 后果

- 控制面每 15 秒刷新周期需要一次短缓存探针，不能每次列表请求都启动 CLI。
- 未配置探针的隔离测试环境仍可运行；生产环境必须配置绝对 CLI 路径并进行关机/恢复实测。
- 在线显示不再等于“注册时曾经在线”，运维需要同时查看连接、校准时间与 adapter 状态。
- 本地门禁与真实关机/恢复演练均完成后，才能宣称该缺口关闭。
