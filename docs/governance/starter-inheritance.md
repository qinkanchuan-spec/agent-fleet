# Hub starter 治理框架继承记录

- 来源：Hub 裸仓 `ssh://gitdev@100.64.0.50/c:/gitrepos/project-stability-starter.git`
- main HEAD：`2370046629fc291a909a057ed08b15ab3c1d5a59`
- 获取方式：2026-12-25 经node-a节点只读克隆（`C:\Users\Rayka\AppData\Local\Temp\pss-readonly`），逐文件 SHA-256 核对后传输；上海云仍无 Hub SSH 私钥，无法直接推拉。
- 原则：门禁脚本、配置、模板与两份工程契约保持与 Hub 字节一致；协作登记表为模板，已按 Agent Fleet 填写。

## 字节一致的文件（SHA-256）

| 仓库路径 | Hub 源路径 | SHA-256 |
|---|---|---|
| `spec_acceptance.json` | `spec_acceptance.json` | `a124bb1bc88196231fbd56a78f589fa59186eb62a8b91b53c61874635fb06db8` |
| `tools/spec_acceptance_gate.py` | `tools/spec_acceptance_gate.py` | `59154928005d4d5ad4509f6d25938d667384a4e84fd999d294ff981c53aa71a8` |
| `templates/changes/SPEC.md` | `templates/changes/SPEC.md` | `069811300b04226f05aee0fc3ddfe1fc321d7bf9f7721dd069eb58bd4016dee7` |
| `templates/changes/tasks.md` | `templates/changes/tasks.md` | `4d68adcc558214de10b8832b844750ca2b48b8c8abbdef2ff8fd728b4c209904` |
| `templates/changes/files.md` | `templates/changes/files.md` | `e3b18a4b76455740579db9fc99fd057fddcbf834d9a3d0f381b50472f1a99035` |
| `templates/changes/QA.md` | `templates/changes/QA.md` | `979707f366dc0bfb0c75456021a1e4143be5eaf8ed9f675d9382ecb2b3af483d` |
| `docs/governance/SPEC_ACCEPTANCE_GATES.md` | `docs/qa/SPEC_ACCEPTANCE_GATES.md` | `984b29c52983ace0cc94fc26cddbdca7d99ddaf4647e7edfa313866c0ac9da46` |
| `docs/governance/evidence_gate.md` | `docs/release/evidence_gate.md` | `6d5d85a12af07a748585b9ebdf472497e7c5b22e280fca0739d12a43dba76f00` |

## 按 Agent Fleet 填写的模板

| 仓库路径 | Hub 源路径 | 说明 |
|---|---|---|
| `docs/collaboration/write_domains.md` | `docs/collaboration/write_domains.md` | 填写 W1/W2/W3 写域 |
| `docs/collaboration/migration_numbers.md` | `docs/collaboration/migration_numbers.md` | 登记 N/A（无 DB 迁移） |
| `docs/collaboration/domain_registry.md` | `docs/collaboration/domain_registry.md` | 登记 governance/control-plane/node-adapter/web-console |
| `docs/collaboration/ledger.md` | `docs/collaboration/ledger.md` | 记录 R-01 Hub 继承对账 |

## 已知上游问题

- `docs/governance/SPEC_ACCEPTANCE_GATES.md` 第 9 节 PowerShell 片段中的环境变量赋值在 Hub 源文件里缺少变量名（如 ` = 'changes/<id>/SPEC.md'`）。本仓库保持与 Hub 字节一致，未擅自修改；实际发布命令以 `spec_acceptance_gate.py check-release` 的环境变量要求为准。

## 未继承的部分（待评估）

- `tools/qa_decision.py`、`tools/qa_adapter.py`、`tools/qa_six_gate.py`、`tools/qa_runtime_receipt.py`、`tools/jev_calibration.py`、`tools/write_domain_kit.py`、`tools/init_write_domain.py`：属 Hub 六道闸与中心认领实现，Agent Fleet 暂未接入；本仓库当前只落地 SPEC 强制验收与证据门。
- `templates/audit/`、`templates/ci/`、`templates/hooks/`：未复制；待后续接入 CI/独立审计框架时评估。
- Hub 裸仓完整账本（`docs/qa/*` 历史报告）未逐条核对；发布仍以 Hub 干净环境复现为准。
