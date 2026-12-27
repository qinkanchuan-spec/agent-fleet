# ADR-0008：待命（online）状态与心跳审计收敛（2026-12-25）

- 状态：已实施
- 背景：ADR-0006 的心跳语义是“在干活才亮、静默置灰”。业主确认后改为增加“待命”状态：适配器存活、智能体空闲可接单时显示 `online`（待命，青色点亮）；有任务/本地会话活动显示 `busy`；适配器停止、正常关闭或本地缺失才显示 `offline`（灰色）。
- 同时发现：空闲卡片原本只上报一次 `offline`，`adapter_last_seen` 只能靠 30 分钟一次的凭证续期推进，低于 15 分钟 stale 阈值，空闲节点会被误判适配器离线。

## 决策

1. 适配器心跳：已映射且本地存在的空闲卡片上报 `online`（待命）；`busy` 与 `online` 每周期重复上报，保持 `status_observed_at` / `adapter_last_seen` 新鲜；本地缺失上报 `offline`；正常 stop 仍 best-effort `offline`。
2. 控制面审计收敛：`update_agent_status` 每次仍更新 `status` 与 `status_observed_at`，但 `agent.status` 审计只在状态真正变化时写入，避免 44 张卡每 30 秒刷审计。
3. 前端文案：`online→待命`、`busy→工作中`、`offline→离线`、`draining→排空`、`unknown→未知`；节点/智能体 pill 中文化，颜色类仍用原 status；统计卡“在线”改为“待命”，小字“已连接、空闲可接单”。地图配色不变（待命青色呼吸、工作中琥珀脉冲）。
4. 语义：`online` = 适配器在线且空闲；`offline` = 适配器停止/本地缺失/节点断连；`adapter_stale` 仍用于识别“网关在线但适配器静默”。

## 验证

- 全量测试 492 项通过（1 skipped）；契约、秘密扫描、JS 语法、`git diff --check` 通过。
- 三节点部署后 `online` 待命点亮；派发任务时 `busy`，任务结束回到 `online`；适配器停止/缺失回 `offline`。
- 真实派发闭环审计链 `task.created → task.claimed → task.running → task.checkpointed → task.done` 通过。
