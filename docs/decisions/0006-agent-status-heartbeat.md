# ADR-0006：节点智能体状态心跳

> 注：待命（online）状态与心跳审计收敛已由 ADR-0008（2026-12-25）修订：空闲=online 待命，适配器停止/本地缺失=offline。
> 注：凭证 TTL 上限与 401 处理已由 ADR-0007（2026-12-25）修订：上限 604800 秒、节点自助续期服务端下限 604800、401/403 改为退避重试。

## 状态

已实现，待验收。2026-12-23。

## 背景

官网正式注册表共有 44 张 AgentCard，其中 40 张工作智能体停留在注册时的 `offline`，`status_observed_at` 均为空，审计中没有任何 `agent.status` 事件。节点 Gateway 执行通道已连接，node-b本地也确实配置了对应工作智能体。因此灰色状态源于缺少节点状态上报，而非节点掉线或智能体不存在。

## 决策

1. 在现有节点适配器中增加可选状态上报器，不新建注册表，也不由前端修改状态。
2. 本地智能体清单通过固定 argv 的 `openclaw agents list --json` 获取，禁止 shell 插值。
3. 本地智能体 ID 到 AgentCard ID 必须显式配置，禁止按显示名称猜测或自动注册。配置示例：
   `AGENT_FLEET_STATUS_AGENT_MAP='{"main":"nodeb-main","coder":"nodeb-coder"}'`。
4. 点亮语义（业主澄清）：只有正在执行活跃任务的智能体才点亮，为 `busy`；显式映射且本地存在、但当前无活跃任务（静默/空闲）的智能体上报 `offline`（灰色）。该 `offline` 表示“无活跃任务”，不是节点离线、也不是进程死亡。映射但本地清单缺失的卡片同样上报 `offline`（仅限显式映射的卡片，仍不自动注册、不按显示名称猜测）。心跳不再把空闲映射智能体批量上报为 `online`；`online` 不再由心跳写入。
5. 适配器开始执行某任务时立即把任务目标智能体上报为 `busy`（点亮）；执行结束后立即恢复 `offline`（灰色）。上报器在内存中保留“上次已成功上报状态”：初始同步对每个映射卡片上报一次（活跃 `busy` / 静默 `offline`）；之后每个周期仅对活跃卡片重复上报 `busy`（推进 `status_observed_at`），静默卡片仅在从 `busy`/`online` 变为 `offline` 时上报一次，已为 `offline` 的静默卡片不再重复 PATCH（减少审计刷屏）。状态变化（task_started/task_finished）必须立即上报；上报失败不更新该内存映射，下一周期重试。周期心跳以适配器当前活跃任务集合重新校准，重启后内存为空、活跃集合为空会把残留 `busy` 校准为 `offline`（重启校准）。

11. **账本点亮（独立常驻心跳的点亮依据之一）**：常驻 `status_reporter` 是独立进程、不运行 `NodeAdapter`，其内存活跃集合恒为空，无法只凭内存点亮。点亮依据改为**控制面任务账本的活跃状态**：新增只读节点接口 `GET /v1/node/tasks/active`（现有 NodeBearer 鉴权 `_node()`，路由置于 `/v1/node/tasks/{id}` 正则之前；归属由鉴权节点决定）。接口只返回当前节点租约下状态在 `('leased','running','checkpointed','cancelling')` 的任务最小摘要（`task_id`/`state`/`agent_id`(目标智能体，可为空)/`fencing_token`，无 `input`、无凭证、无完整任务数据；Store：`list_node_active_tasks(node_id)`）。节点侧 `Client.get_active_tasks()` 调用该接口并沿用 Auth/Transient/ControlPlane 错误分类（畸形响应信封以 `ControlPlaneError(invalid_active_tasks_response)` fail-closed）。`StatusReporter` 增加可选 `active_task_loader`（默认 `None`，直接构造的旧测试行为不变）：每次同步时将内存活跃集合与账本返回中 `agent_id` 属于本节点显式映射集合的项取并集；`_build_from_env` 传入 `client.get_active_tasks`，`NodeAdapter` 构造 `StatusReporter` 时同样传入（同进程内 task_started/task_finished 仍即时转换，账本并集只是兜底）。**普通聊天与后台定时任务不经过任务账本，不会经账本点亮**；只有经账本 claim/running 的任务才经此来源点亮（本地独立活动见第 12 条）。账本不可达/5xx/非 list/畸形条目时：跳过本次同步（返回 `failed`、仅记脱敏 code），保留上次已上报状态，绝不把可能正忙的智能体误置灰（Hub 不可达跳过而非误置灰）；`AuthError` 仍按鉴权失败显式停止。静默 `offline` 去重、活跃 `busy` 每周期重复、凭证自续期与 token 文件逻辑不变。
12. **本地会话点亮（业主澄清：节点独立在干活也要点亮；2026-12-23 实机审计后收紧真实性）**：第 11 条账本点亮只覆盖经控制面流转的任务；普通聊天与后台会话经节点本地 Gateway 独立执行、不走账本。业主澄清“节点独立在干活”同样应点亮，并于 2026-12-23 在node-a zxerp_v2 实测其本地会话库 `~/.openclaw/agents/zxerp_v2/agent/openclaw-agent.sqlite` 的 `session_nodes`：当前活跃行 `status=None`、`updated_at`/`last_interaction_at` 持续更新为当前时间。**同日实机审计推翻了初版两层判定**：node-a地图 4 个 busy 中，`tester`/`coder` 最新会话实为 `done`（当时因终态 10 分钟宽限点亮，后于 2026-12-26 由业主确认保留该宽限）、`main` 的 cron 会话 `updated_at` 已 9 小时前却因 `last_interaction_at` 刚刷新被 `max()` 点亮——“刚干完”与“定时记账”都被误报为“正在工作”。点亮依据仍为**控制面任务账本活跃任务 ∪ 节点本地活跃会话**，但本地判定收紧为：只有可证明的活动才点亮，终态仅在短宽限内点亮，cron 永不点亮，无状态行只认短窗口内的推进时间戳（2026-12-26 业主确认保留终态宽限，接受任务结束后最多约 10 分钟的高亮延迟）：
    - **扫描范围（只读元数据，绝不读取正文）**：`StatusReporter` 增加可选 `session_activity_loader`（默认 `None`，直接构造的旧测试行为不变），生产接线（独立常驻入口的 `_build_from_env` 与 `NodeAdapter` 构造时）传入 `make_local_session_activity_loader(...)`。其扫描根目录默认为 `Path.home()/'.openclaw'/'agents'`（可由 `AGENT_FLEET_STATUS_SESSIONS_ROOT` 覆盖，测试用），对每个智能体子目录只读打开 `<agent_id>/agent/openclaw-agent.sqlite`（SQLite `mode=ro` URI，绝不写库），**只查询 `session_nodes` 的元数据列** `session_key/status/updated_at/last_interaction_at/last_activity_at/archived_at`，绝不读取 transcript/message/input/entry 正文；单 agent 的 SQLite 异常只记脱敏 code（`local_session_db_unreadable`，不含行内容）并跳过该 agent，缺目录/缺 DB 静默跳过，扫描函数本身不因单个坏库崩溃。
    - **严格活跃判定**（时间戳兼容 epoch 毫秒/秒与 ISO 文本；活动新鲜度只取 `max(updated_at, last_activity_at)`，**故意不含 `last_interaction_at`**——审计发现 cron 行的 `last_interaction_at` 在无任何工作时也会刷新；`archived_at` 非空的会话永不点亮）：**显式工作态** `status ∈ {running,active,busy,in_progress,working}` 且新鲜度 ≤ `AGENT_FLEET_STATUS_SESSION_RUNNING_MINUTES`（默认 **120 分钟**，须 >0）→ 活跃（显式状态是执行的正面证据，允许长窗口覆盖低频触碰 `updated_at` 的长任务）。**无状态行** `status` 为 None/空且新鲜度 ≤ `AGENT_FLEET_STATUS_SESSION_UNKNOWN_MINUTES`（默认 **2 分钟**，须 >0）→ 活跃（无状态只是弱证据：真正在跑的普通会话每轮都会推进 `updated_at`，30 秒心跳下 2 分钟≈4 个周期足以保持点亮；仅静止躺着的无状态行数分钟内回灰，不再误亮 2 小时）。**终态**（`done/failed/killed/timeout/cancelled/error/completed/stopped/aborted` 等）仅在新鲜度 ≤ `AGENT_FLEET_STATUS_SESSION_RECENT_MINUTES`（默认 **10 分钟**，须 >0）的结束后宽限内点亮，超窗回灰（2026-12-26 业主确认接受该延迟，保留宽限以覆盖短任务在两次 30 秒心跳之间完成的情况）；**未知非空状态永不点亮**。**cron/internal-session-effects 会话**（`session_key` 任一段等于 `cron` 或 `internal-session-effects`，段精确匹配）无论 status/时间戳永不作为本地点亮来源；经控制面流转的 Fleet 任务不受影响，仍由第 11 条任务账本并集点亮。`AGENT_FLEET_STATUS_SESSION_RECENT_MINUTES`（默认 10 分钟，须 >0）控制终态宽限；`AGENT_FLEET_STATUS_SESSION_UNKNOWN_MINUTES` 控制无状态短窗口；`AGENT_FLEET_STATUS_SESSION_ACTIVE_MINUTES` 仍覆盖运行窗口。
    - **并集与映射**：每次同步计算活跃卡片时取并集 **内存活跃集合 ∪ 控制面任务账本活跃任务 ∪ 节点本地活跃会话**；本地活跃会话先得到本地 `agent_id` 集合，再按本节点**显式映射**映射到 card_id 才能点亮（未映射的本地智能体忽略，不按显示名称猜测、不自动注册），与账本并集同口径。本地会话点亮后仍沿用既有语义：活跃 `busy` 每周期重复上报、静默 `offline` 去重、task_started/task_finished 立即转换、凭证自续期与 token 文件不变。
    - **失败不误置灰**：会话 loader 失败（异常/畸形返回）与第 11 条账本 loader 同策——记录脱敏 code、跳过本次同步、保留上次已上报状态，绝不把可能正忙的智能体误置灰；`AuthError` 仍显式停止。须注意同一取舍的另一面：Hub 不可达时账本查询失败同样跳过同步（本周期按账本无法确认），但本地会话扫描走节点本地文件、不依赖 Hub；两侧任一 loader 失败整轮跳过，因此 Hub 长时间不可达期间状态冻结在上次成功上报值（不是实时活性声明，控制面无状态 TTL 的既有边界不变）。
    - **窗口语义**：普通聊天/后台会话在窗口内会点亮卡片；会话结束（终态）在 10 分钟宽限后回灰、cron 记账永不点亮、无状态行停止推进 `updated_at` 超过 2 分钟后回灰；“点亮”表示“有可证明的近期活动”，不表示此刻进程正在执行某一瞬间。
13. **本地清单有界缓存（实机 `agents list` 约 33 秒）**：本地智能体清单 CLI 在真实节点实测耗时约 32.9 秒，而心跳周期 30 秒、旧 CLI 超时仅 10 秒，导致每轮 `local_list_timeout`、周期同步被跳过、旧忙状态难以及时校准。改为：CLI 超时与控制面请求超时解耦，`AGENT_FLEET_STATUS_LOCAL_LIST_TIMEOUT_SECONDS`（默认 **60 秒**，须 >0，容忍实测延迟并留余量）；成功清单在内存缓存 `AGENT_FLEET_STATUS_LOCAL_LIST_CACHE_SECONDS`（默认 **300 秒**，`>=0`，0 禁用），TTL 内直接复用、不重复跑慢 CLI（杜绝“30 秒周期跑 33 秒 CLI”）；过期后重试，失败时若缓存年龄 ≤ 3×TTL（默认最长 15 分钟）继续用缓存并记脱敏 `local_list_stale_cache code=<sanitized>`，超过界限或冷启动无缓存则 fail closed（跳过本轮同步、保留上次状态）。缓存年龄用单调时钟，永不无限期伪装成功。
6. 正常停止时尽力上报 `offline`；异常断网或进程被杀不承诺离线送达。当前控制面没有状态 TTL，因此突然崩溃可能保留最后一次状态，此限制必须写明，不能宣称实时进程级活性。
7. 状态心跳使用现有节点凭证调用 `PATCH /v1/agents/{agent_id}/status`，节点身份仍由凭证绑定。鉴权失败必须显式停止并记录错误码；瞬时网络或 5xx 失败只记录脱敏错误类型/码，下周期重试。
8. 未配置映射或未显式启用时，状态上报器不运行，现有任务适配器行为不变。
9. 提供一个 `--once`  dry-run/单次入口用于验收；先写隔离数据库测试，再在真实节点短期凭证下灰度。
10. 节点凭证自续期（常驻心跳的前置条件）：现有签发 TTL 上限 3600 秒，常驻节点必须能自动续期，否则起跳后最长 1 小时即失效。新增节点自助续期接口 `POST /v1/node/credentials/refresh`：仅接受 NodeBearer（经 `_node()` 鉴权；控制面 Bearer 与浏览器会话 Cookie 均不接受），请求体仅允许可选 `ttl_seconds`（60..604800 校验；ADR-0007 起节点自助续期服务端下限 604800），为当前鉴权节点签发**新**凭证且**不吊销旧凭证**（旧凭证保留到自然到期，节点可平滑切换）；返回与签发接口一致的字段（含 `token` 明文一次）；审计事件 `node_credential.refreshed` 只含 credential_id/node_id/操作者/结果，不含 Token 或摘要。节点侧 `StatusReporter` 在周期模式启动时先刷新一次、之后按 `AGENT_FLEET_STATUS_TOKEN_REFRESH_SECONDS`（默认 1800，须 >0）间隔刷新；`--once` 不刷新。刷新成功后以原子替换（同目录临时文件 + rename，0600 权限；Windows 下尽量限制 ACL 并要求运维把文件放在受保护目录）写回 `AGENT_FLEET_NODE_TOKEN_FILE`，并通过 `Client.set_token()` 更新内存 token；当 `AGENT_FLEET_NODE_TOKEN` 为空且 token 文件存在时，节点配置从该文件读取初始 token。刷新瞬时失败仅记脱敏 code 并继续用旧 token；刷新遇 AuthError 标记 `auth_failed` 并停止，周期模式 `main()` 返回非零退出码，便于计划任务/守护重启。自续期边界：旧凭证保留到到期（不立即吊销）；节点必须能安全保存 token 文件（仅节点进程可读、不得入 Git/日志）；Hub 长时间不可达超过当前 TTL 后旧凭证到期即无法再自助续期，须重新引导（由 node-manager 重新签发）；自续期不宣称实时活性，状态仍是“最近一次成功上报”的快照。

## 不包含

- 不修改 AgentCard 配置、能力、归属或注册表。
- 不把 30/300 逻辑注册规模解释为常驻进程。
- 不实现 exactly-once、foreground checkpoint 或跨节点迁移。
- 不在未获授权时修改真实节点服务、Gateway、systemd、Nginx 或 shell 配置。
- 自续期不引入 KMS/HSM、OAuth/OIDC/JWT 或节点自动入网；不保存明文到控制面（仍只存 SHA-256 摘要）；不吊销旧凭证，故旧 Token 在其 TTL 窗口内仍可用，节点须妥善保管 token 文件，泄露窗口以旧凭证到期为准。

## 验收门禁

- 显式映射只上报本节点拥有的卡片；未映射本地智能体不会自动注册。
- 本地清单获取失败时不得批量修改任何卡片状态；本地清单缺失的已映射卡片校准为 `offline`。
- `busy → offline` 状态转换可测试：task_started 立即点亮 `busy`，task_finished 立即回灰 `offline`；空闲映射智能体为灰色 `offline` 而非 `online`。
- 正常停止尽力 `offline`；网络失败、鉴权失败、非法清单均有明确且脱敏的行为。
- 静默卡片不重复上报、活跃卡片重复推进 `observed_at`、失败不更新去重内存且下周期重试、重启校准均可测试；初始同步全量上报一次（活跃 busy/静默 offline），`--once` 同样报告灰色且不刷新凭证恰一次。
- 状态仍无 TTL：突然崩溃可能保留最后一次 `busy`，正常停止才尽力 `offline`；不得宣称实时进程级活性。
- 新增测试与既有节点适配器、状态心跳、契约和秘密扫描全部通过。
- 真实节点验收必须显示控制面 `status_observed_at` 前进、审计出现 `agent.status`，并以地图接口读数验证；不能只以本地 PASS 宣称完成。
- 自续期门禁：刷新接口只接受 NodeBearer（控制面 Bearer/会话 Cookie 被拒）；签发新凭证且旧凭证在到期前仍可用；TTL 边界 60/604800 与非法值；`node_credential.refreshed` 审计不含 Token/摘要；token 文件读取与 0600 原子写入；周期模式刷新后新 token 被实际使用（心跳/claim 成功）；`--once` 不刷新；刷新瞬时失败继续用旧 token、Auth 失败停止且周期 `main()` 非零退出；全程日志不含 token。
- 账本点亮门禁：`GET /v1/node/tasks/active` 只接受 NodeBearer、只返回本节点租约且状态在 `('leased','running','checkpointed','cancelling')` 的最小摘要（无 `input`）；`Client.get_active_tasks` 错误分类正确且畸形信封 fail-closed；`StatusReporter` 带 loader 时账本活跃任务点亮 `busy`、任务结束后回灰 `offline`、loader 失败（网络/5xx）与畸形响应均不误置灰（跳过同步、保留上次状态）、loader AuthError 停止；独立 `status_reporter --once` 在账本有任务时点亮且不刷新凭证恰一次。普通聊天/后台定时任务经账本不点亮，但按第 12 条可经本地会话元数据点亮（不再宣称“普通聊天永不点亮”）。
- 本地会话点亮门禁：临时目录 + 临时 sqlite `session_nodes` 覆盖——`status=None/空` 且 `updated_at` 或 `last_activity_at` 在无状态短窗口（默认 2 分钟）内→活跃、超窗（旧 null 数天前/30 分钟前）→不活跃、`running` 等显式工作态在长窗（默认 120 分钟）内→活跃且超长窗→不活跃、`done/failed/killed/timeout/cancelled/error/completed/stopped/aborted` 等终态在宽限（默认 10 分钟）内→活跃、超宽限→不活跃、未知非空状态→不活跃、仅 `last_interaction_at` 新鲜（`updated_at` 旧）→不活跃、`cron:`/`internal-session-effects:` 会话键在任意状态/时间戳下→不活跃、混合普通行仍可点亮、`archived_at` 非空→不活跃、缺 DB/目录跳过、SQLite 损坏不崩溃仅跳过该 agent 且日志不含正文标记；配置 `AGENT_FLEET_STATUS_SESSION_RUNNING_MINUTES`（默认 120，>0）/`AGENT_FLEET_STATUS_SESSION_UNKNOWN_MINUTES`（默认 2，>0）/`AGENT_FLEET_STATUS_SESSION_RECENT_MINUTES`（默认 10，>0，控制终态宽限）/`AGENT_FLEET_STATUS_SESSIONS_ROOT` 生效且拒绝非正值、repr 不含 token；reporter 并集（内存∪账本∪本地）只点亮本节点显式映射卡片、本地会话暗时账本仍能点亮、会话结束后回灰、会话 loader 失败（异常/畸形/瞬时错误）不误置灰、AuthError 仍停止；`NodeAdapter` 与 `_build_from_env` 默认接线会话 loader。本地扫描只读元数据列、不读 transcript/message/input。
- 本地清单缓存门禁：TTL 内不重复调用慢 CLI（计数断言）、TTL 过期后重试一次、缓存禁用（0）时每轮调用、刷新失败且缓存年龄在 3×TTL 界内→继续同步并记 `local_list_stale_cache` 脱敏码、超界/冷启动无缓存→fail closed 不改任何卡片状态；CLI 超时配置与控制面请求超时解耦且生效。
