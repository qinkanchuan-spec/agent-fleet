# ADR-0001：采用分层架构，不把 OpenClaw 堆成分布式任务平台

- 状态：Accepted for SPEC draft
- 日期：2026-12-20

## 背景

目标是保留各节点独立 OpenClaw Gateway，同时由上海云统一管理当前 30 个、远期约 300 个逻辑智能体。OpenClaw 文档与相关 issue 表明，分布式接管、通用 foreground checkpoint 与 exactly-once 不能作为原生保证。

## 决策

1. OpenClaw 留在节点本地，承担人格、记忆、技能、工具和聊天入口。
2. A2A/AgentCard 形态用于发现与任务契约参考。
3. Conductor OSS 作为首选持久工作流 PoC 候选，Hatchet 作为替代。
4. 节点执行适配器自建，负责本地调用、checkpoint、outbox/inbox 与可靠回传。
5. 上海云持有唯一权威注册表和任务账本；Example官网只做可视化与受控操作入口。
6. 30/300 是逻辑注册规模，执行单元按需创建。

## 后果

- 增加持久工作流与适配器的部署、运维成本。
- 需要自行实现并验证幂等、fencing、checkpoint 与恢复语义。
- 专属智能体任务不能静默跨节点迁移。
- 第三方引擎与规模表现必须通过分阶段 PoC，不能仅凭 README 决策。
