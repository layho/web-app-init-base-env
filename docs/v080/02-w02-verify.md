# V0.8.0 W02 · Verify 可信规则、证据与 Ready 门禁接线

执行任务：#300。父计划 #279。落实 #271 QG03/QG06 与 P0-1/P0-2/P0-7 的首批接线；
不新增审批、独立 AI Review、第二 CI 或调度器。

## 1. 交付组件

| 组件 | 路径 | 说明 |
|---|---|---|
| Verify 库/CLI | app/verify.py | 规则快照加载（摘要校验）、八类类别检查执行、失败定位/修复建议、证据记录、CLI（snapshot/run/evidence） |
| 可信规则快照 | app/verify_rules_snapshot.json | SHA-256 钉在 `app.verify.SNAPSHOT_DIGEST`；候选修改快照即摘要不匹配 → 拒绝 |
| Ready 门禁接线 | deploy/agent_service/project.py `verify_ready` | 标记 PR Ready 前运行；规则实现与快照均从已批准 base 提交解析（`git show {base}:…`），候选不能自改规则放行；通过后写 `.verify/evidence-<head>.json` |
| 静态调用点基线 | tests/fixtures/platform_call_sites.json + tests/test_platform_registry.py | 新增/删除/编辑外部命令调用行即失败（W01 交付，W02 复用为 security_recovery 检查 R-QG-REG） |
| 测试 | tests/test_verify.py | 快照完整性、篡改拒绝、检查执行、必要失败阻断、base 规则优先于候选编辑、证据绑定与脱敏 |

## 2. 首批规则

| 规则 | 类别 | 必要性 | 检查 |
|---|---|---|---|
| R-QG-PS | platform | required | 真实 ps 快照解析（Soak A 样本防复发） |
| R-QG-REG | security_recovery | required | 调用点登记守卫（pytest test_platform_registry） |
| R-QG-PLAT-TESTS | platform | required | tests/test_platform_adapter.py 回归 |
| R-QG-HIST-SYNC | history_regression | required | 任务/回执同步历史回归（#329 类缺陷） |
| R-QG-ENV / R-QG-E2E / R-QG-EVID | environment / full_chain / evidence | observation | 占位观察规则；W03 缺陷库/E2E 与 W09 实机矩阵接入后升级 |

necessity=required 的 fail/unknown 阻断 Ready；observation 只记录不阻断。检查崩溃/超时一律视为失败，不降级为通过。

## 3. 可信边界

- 执行身份与候选绑定：evidence 记录 host/project/environment/head/base/rules_version/rules_digest，
  不包含秘密；本地证据与正式 MacCI 回执分离，本地通过不替代正式回执。
- 候选自改规则无效：verify_ready 从 base 提交解析 verify.py 与快照（VERIFY_FILES），
  pytest 子进程以 VERIFY_ROOT 钉在已检出候选工作树；候选修改快照/规则实现不影响门禁。
- 复用既有机制：Ready 前阻断通过 ProjectError 进入既有 executor 修复回派路径；
  不新增队列/状态机。

## 4. 已知边界（未验证项，如实登记）

- adopted（既有 Owner PR 直接绑定检查提交）路径不经过本门禁，仍依赖正式 MacCI 回执与既有发布门禁；
  如需覆盖后续在既有授权下扩展。
- R-QG-ENV/R-QG-E2E/R-QG-EVID 为 observation 占位；真实环境指纹、Playwright 端到端与
  证据一致性检查随 W03/W09 落地。
- 规则快照增删需同时更新 SNAPSHOT_DIGEST 并走正常 PR/MacCI 流程（规则变更候选本身
  仍以旧基线规则评审，不自批）。
