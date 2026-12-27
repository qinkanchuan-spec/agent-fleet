# SPEC 强制验收门槛（2026-12-19）

> 适用范围：ArcFlow ERP、CustomerB ERP V2、CustomerA ERP、WMS v2，以及从 project-stability-starter 创建的新项目。
> 原则：**没有量化预算就没有 SPEC；没有独立证据就不能发版。**
> 本文件是工程契约，不读取客户数据库、不启动客户服务、不替代 Tester/Auditor。

## 1. 性能预算与数据规模

每个涉及列表、搜索、下拉、报表、导出的 SPEC 必须填写：

| 项目 | 默认门槛 | 说明 |
|---|---|---|
| 库存测试数据量 | ≥ 5,000 条 | 本地合成/脱敏数据 |
| 出库测试数据量 | ≥ 20,000 条 | 本地合成/脱敏数据 |
| 首屏业务行数 | ≤ 120 | 库存 + 出库等合计 |
| DOM 节点 | ≤ 30,000 | 真实浏览器测量 |
| 服务端页面 HTML | ≤ 1.5 MB | SPA 另记初始 JSON 体积 |
| 主查询 p95 | ≤ 500 ms | 注明样本数和环境 |
| 联合查询 p95 | ≤ 300 ms | 仓库 + 关键字 + 颜色等 |

项目已有更严标准时按更严标准执行。禁止用几十条数据或 `test_client` 代替真实浏览器性能证据。

## 2. 安全基线

所有写路径和敏感读取路径必须覆盖：

- CSRF；
- 页面权限与 API 权限同时校验；
- 跨仓库、跨租户、跨对象越权；
- 存储型 XSS、反射型 XSS；
- SQL 注入、排序字段注入、参数注入；
- 敏感字段未授权时**不返回**，不能只靠前端隐藏；
- 导出、搜索建议、排序结果不存在敏感数据侧信道；
- 停用、降权、改密后的旧会话失效。

## 3. 迁移与兼容性

涉及数据库、API、HTML→Vue、旧系统替换时必须说明：

- 迁移 revision、单 head、索引与 `EXPLAIN`/执行计划；
- expand-contract 与回滚兼容性；
- 旧页面/旧 API 的行为对照；
- 分页、筛选、排序、已选值状态保持；
- SQLite WAL 备份使用在线 backup API，禁止直接复制主库文件；
- 不自动回填历史业务数据；回填规则需人工批准。

## 4. 真实浏览器 Smoke 与坏样本自证

- 必须走真实用户路径并截图；
- 必须证明 Smoke 能抓失败：至少一个故意坏样本被拦截；
- favicon、字体、console、pageerror 不得过度豁免；
- 无解释的 SKIP、豁免、基线新增均视为未通过。

## 5. 独立 Tester/Auditor 证据

- Tester 与 Coder 分离；
- Auditor 与实施分离；
- 报告必须包含实际模型、run/session、commit/tree、证据哈希；
- Coder 自测报告不能替代独立报告。

## 6. 发布硬出口

`performance`、`security`、`migration` 三项必须全部 `PASS`。
缺证据、状态非 PASS、存在未解释 SKIP、P0/P1 未关闭，一律 `BLOCKED / NO-GO`。

## 7. 证据目录

```text
changes/<change-id>/evidence/
├── summary.json
├── performance.txt
├── security.txt
├── migration.txt
├── browser_smoke.txt
├── tester_report.md
└── auditor_report.md
```

`summary.json` 示例：

```json
{
  "performance": "PASS",
  "performance_artifacts": ["performance.txt"],
  "security": "PASS",
  "security_artifacts": ["security.txt"],
  "migration": "PASS",
  "migration_artifacts": ["migration.txt"],
  "browser_smoke": "PASS",
  "browser_smoke_artifacts": ["browser_smoke.txt"],
  "tester_report": "PASS",
  "tester_report_artifacts": ["tester_report.md"],
  "auditor_report": "PASS",
  "auditor_report_artifacts": ["auditor_report.md"]
}
```

## 8. 门禁命令

```powershell
python tools/spec_acceptance_gate.py validate
python tools/spec_acceptance_gate.py check-spec --spec changes/<id>/SPEC.md --evidence-dir changes/<id>/evidence
python tools/spec_acceptance_gate.py selftest
```

`validate` 接入快速门禁，防止项目丢失框架；`check-spec` 用于具体变更发版前验收。
## 9. 发版硬出口

`powershell
 = 'changes/<id>/SPEC.md'
 = 'changes/<id>/evidence'
python tools/spec_acceptance_gate.py check-release
`

项目发布入口已接入：ArcFlow --release-evidence、CustomerB --release-spec/ZXERP_RELEASE_GATE=1、CustomerA --release/FB_RELEASE_GATE=1、WMS --release-spec/WMS_RELEASE_GATE=1。未设置 SPEC 或证据目录时 fail-closed。
