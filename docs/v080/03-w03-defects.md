# V0.8.0 W03-A · 永久缺陷库与有界止损（P0 子交付一）

执行任务：#301（落实 #271 QG04/QG05 首批）。前置 W02 已合并。
子交付边界：缺陷库 + 同根因止损接线；属性测试（P0-4）、差异测试（P0-5）与真实
Playwright 端到端（P0-3）为后续 W03 子交付，如实登记不冒充完成。

## 1. 交付组件

| 组件 | 路径 | 说明 |
|---|---|---|
| 缺陷库 | app/defects.py + app/verify_defects.json | 10 条首批真实缺陷：事故/根因/漏检原因/最小复现/修复 SHA/确定性守卫测试或规则/适用范围；注册测试强制每条记录解析到真实存在的守卫 |
| 有界止损 | app/stop_loss.py | MacCI 失败签名规范化（(file,test) 集合，与 run_id/时间无关）+ 同根因两击后停止机械重试 |
| 接线 | deploy/agent_service/execution.py request_repair | 失败回执修复重派前统计历史 repair 执行签名；同根因第三次起插入 `stop-loss-<run_id>` 失败行（reason=stop_loss_same_root_cause），不再派发，工作台可见真实阻塞 |
| 制品重钉 | deploy/agent_service/macos_executor.py | DIGEST=`d577cc4d…752818`（execution.py 变更） |

## 2. 首批缺陷记录（真实证据）

D-001 BSD ps GNU 宽度（Soak A，W01 修复）；D-002 activity 查询缺 JOIN（#329 修复）；
D-003 升级 Draft/MacCI 死锁（W05 修复）；D-004 验收基线变更死锁（#336 修复，SHA 待合并后回填）；
D-005 跨 UID 回执 reader ACL（宿主修复，注册为 host 类）；D-006 console 夹具字面换行（#329）；
D-007/#269 前端 ESM 同步遗漏；D-008/#275 模板 control 包/类型声明；D-009/#267 任务同步增量；
D-010/#273 调度 IPC 漂移。全部带修复 SHA 与守卫测试/规则指针。

## 3. 止损语义

- 签名只取 pytest (file,test) 或 category，排序去重、上限 12 项；run_id/时间戳/重试序号
  不改变签名 → 换 SHA/会话/Agent 不重置账本。
- 同一任务历史 repair 执行（跨执行行、含已合并候选）累计：同签名 2 次 → 第 3 次拒绝派发，
  要求根因诊断；签名变化（真实修复尝试）重新允许。空签名按 unknown 处理，同样受限。
- 与既有 MAX_INTERRUPTION_ATTEMPTS 互不替代：本机制针对 MacCI 失败修复回派。

## 4. 测试与验证

- tests/test_stop_loss.py（签名规范化/两击止损/unknown 关闭）、tests/test_defects.py
  （schema/守卫存在性/SHA 形态）7 项；受影响 50 项全过；全量 pytest 1100 passed。
- 正式 MacCI 回执待队列；浏览器验证不适用（后端服务逻辑）。

## 5. 未验证项

- D-004 fixed_sha 为 PENDING（#336 合并后回填）；P0-3 E2E/P0-4 属性/P0-5 差异测试与
  W03 完整故障矩阵为下一子交付；同根因止损的真实三连失败端到端由 W16 集成验收覆盖。
