# 可观测与发布证据门

## 1. 最小运行时信号

- HTTP：request ID、方法、路由模板、状态码、耗时、响应大小、错误分类。
- 日志禁止记录 query string、请求体、Authorization/Cookie、token、SQL 绑定参数。
- `/livez` 只反映进程存活；`/readyz` 检查权威依赖与迁移版本，未就绪返回安全 503。
- `/metrics` 只暴露计数/耗时/直方图，标签不得含用户输入、SQL、订单号等高基数字段。
- DB：真实 engine 事件记录耗时、rowcount、归一化 SQL 指纹、慢查询与异常分类；不 commit/rollback、不改变业务事务。

## 2. 发布证据契约

证据至少绑定：schema、commit、dependency_hash、generated_at、producer、status、dirty=false、license/SBOM/vuln 结果。

以下情况一律 NO-GO：缺件、过期、未来时间、dirty、commit/依赖漂移、扫描失败、离线跳过、坏 JSON、未知 schema。

发布校验必须**当场重新查询 Git 状态**，不能只信证据生成时的 `dirty` 字段；查询失败也按 dirty 未知拒绝。扫描器退出码为 0 但输出 SKIP（例如前端依赖未安装、离线）仍必须映射为非 pass。SBOM/证据的声明哈希应按生成时的同一序列化口径重算，并验证文档结构、组件数和依赖清单。

必须用负向样本证明：干净采集后修改任意文件、license SKIP、SBOM 哈希或文档篡改，都会让发布门非零退出。

## 3. 接线

- 普通 pre-push：fast/db/net/pytest；环境缺失按既有规则明确 SKIP。
- 发版路径：`FB_RELEASE_GATE=1` 或 `--release` 必须执行安全证据门，失败不得降级 SKIP。
- 安装器内置 hook 与仓库模板必须一致；重装后真实执行包装器验证正常/失败路径。
- 本机 hook 可被绕过；共享仓库必须加服务端 hook/CI 在权威分支重复校验。

## 4. 证据归档

证据绑定最终 commit，在干净工作树/隔离 worktree 生成；归档到发布回执并记录哈希。代码或 SPEC 变化后原证据作废，必须重新采集、Tester 与 Auditor。
