# SPEC — <变更 ID / 标题>

> 状态：draft / spec_confirmed / arch_approved / implementing / testing / auditing / deliver_ready / released / verified
> Owner：<角色/团队>　域：<domain_code>　确认日期：<YYYY-MM-DD>

## 1. 背景与目标
- 一句话目标：
- 用户/角色：
- 非目标：
- 关联需求/事故：

## 2. Requirements

### Requirement: <名称>
<系统 SHALL …>

#### Scenario: 正常路径
- WHEN：
- THEN：

#### Scenario: 边界/异常
- WHEN：
- THEN：

## 3. 数据不变量
| 不变量 | 纪律/并发测试 | 违反动作 |
|---|---|---|
| <例如出库不得超可用库存> | <唯一约束/条件更新/锁测试> | <拒绝/回滚/告警> |

## 4. 数据模型与迁移
- 新增表/字段：
- 表归属域：
- 迁移 revision：
- expand-contract：
- 回滚兼容性：

## 5. 接口契约
| 方法 | 路径 | 入参 | 出参 | 错误码 | 并发键 |
|---|---|---|---|---|---|

## 6. 强制验收门槛

> 本节为硬出口，不得删除；未填写或仍含占位符不得进入实现。

### 6.1 性能预算与数据规模
| 指标 | 预算 | 实测 | 证据 |
|---|---|---|---|
| 库存测试数据量 | ≥ 5,000 | | |
| 出库测试数据量 | ≥ 20,000 | | |
| 首屏业务行数 | ≤ 120 | | |
| DOM 节点 | ≤ 30,000 | | |
| HTML / 初始 JSON | ≤ 1.5 MB / 项目另定 | | |
| 主查询 p95 | ≤ 500 ms | | |
| 联合查询 p95 | ≤ 300 ms | | |

### 6.2 安全基线
- CSRF：
- 页面/API 授权：
- 跨仓/跨租户/跨对象：
- XSS / 注入：
- 敏感字段与导出：
- 旧会话失效：

### 6.3 迁移与兼容性
- 迁移链单 head：
- 索引与执行计划：
- 旧 HTML/API → 新实现对照：
- 分页/筛选/排序/已选状态：
- 回滚与备份恢复：

### 6.4 真实浏览器 Smoke 与坏样本自证
- 用户路径与截图：
- 坏样本及拦截结果：
- SKIP/豁免说明：

### 6.5 独立 Tester/Auditor 证据
- Tester 报告/run/session/模型：
- Auditor 报告/run/session/模型：
- commit/tree 与证据哈希：

### 6.6 发布硬出口
- performance：PASS / FAIL
- security：PASS / FAIL
- migration：PASS / FAIL
- 结论：GO / NO-GO

## 7. 框架落点与影响面
| Requirement | 层级 | 新增文件 | 新增表 | 权限码 | 页面路由 | 直接测试名 | 共享状态 |
|---|---|---|---|---|---|---|---|

## 8. 验收与证据
| Requirement | 验证手段 | 测试名/命令 | 证据路径 |
|---|---|---|---|

## 9. 风险与回滚
- 风险：
- 缓解：
- 剩余风险：
- 是否阻断上线：
