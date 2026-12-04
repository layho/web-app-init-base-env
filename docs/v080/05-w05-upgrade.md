# V0.8.0 W05 · 派生应用自动升级：Draft/MacCI 死锁与过期 PR 对账

执行任务：#302。父计划 #279（评论 7383871221 要求）。前置 W00/W01/W02 均已合并。

## 1. 死锁根因

`upgrade_scheduler` 创建 Draft 升级 PR；`upgrade_auto_merge.promote` 要求可信 MacCI
success 才解除 Draft；`deploy/macci/runner.py` 默认跳过 Draft（`test_requested` 仅
explicit 例外）→ 合法升级 Draft 永远等不到测试 → 循环等待（Panel #15/#16 现场案例）。

## 2. 修复（本包交付）

### 2.1 受控测试准入（自动 Ready 等价路径，用户已批准）
- `upgrade_auto_merge.validated_upgrade(..., require_macci=False)` 抽取与
  promotion 完全相同的身份/Owner/repo/分支/单提交/升级报告/文件范围校验，
  `admission_gate` = 该校验（不要求回执）；`promotion_gate` 行为不变（require_macci=True）。
- `admit(repo, row, app_sha, target_sha)`：双重校验 + 分支 SHA 复核后，仅对
  `base-upgrade/<目标>` 单提交 Draft 调用 GraphQL Ready；已 Ready 的 PR 无额外写入。
- 调度器在 `promote` 失败且原因为 `macci_not_success_or_untrusted` 时调用 `admit`，
  记录 `upgrade_admitted`（等待正式测试）；其余失败原因不触碰 Ready。
- 普通开发 Draft 不经过任何上述门禁，不放行。

### 2.2 过期 PR 安全对账
- `safe_replace`：仅关闭「目标已过期 + 仍是 Draft + 单一调度器提交（无人工修改）+
  无在途/成功状态（只有终态 failure/error 或从未测试）」的升级 PR；关闭前写固定说明
  评论并保留记录；目标为当前版本的 PR 永不关闭。
- 调度器对 non-ancestor 旧目标先尝试安全替换（`upgrade_replaced`），
  不可替换（有人工提交/在途/成功证据）保持 `upgrade_review_required`。
- 已测试且符合原策略的不可变祖先仍按原 promote 路径推进（原行为不变）。

### 2.3 门禁保持不变
- 合并仍要求：owner 状态 + 精确 base/merge + merge parents == [app_sha, head] +
  计划报告一致 + 文件范围一致 + 二次预检；不强制合并、不伪造回执。
- API 端点白名单窄扩展：`PATCH /pulls/{n}`（仅关闭）、`POST /issues/{n}/comments`（固定文案）。

## 3. 测试与验证

- 单元：tests/test_upgrade_auto_merge.py + tests/test_upgrade_scheduler.py 共 37 项
  （准入正反例、人类提交拒绝、在途/成功/终态失败状态矩阵、替换与重规划、promote 等价回归）。
- 已审核哈希重钉：tests/test_v060_w09_isolated_lifecycle.py RESERVED_SHA256 仅更新
  本包实际修改的两个文件（upgrade_scheduler.py、upgrade_auto_merge.py），其余保护不变。
- 本机全量 pytest 结果随 PR 记录；正式 MacCI 回执待队列。
- 真实浏览器冒烟（本地隔离实例，port 18999）：登录/工作台/开发任务/更新记录/运行诊断/
  系统设置 8/8 通过，无 JS 错误（favicon 缺口已登记 W06）。

## 4. 验收与边界

- Panel #15/#16 回归样本覆盖：过期 Draft、当前 Draft 无回执、测试失败、候选漂移、
  重复触发（调度器单线程 tick 锁 + admit 幂等）、权限拒绝（非 APPROVED_REPOS 不动）。
- 未验证项：真实 Panel 仓库端到端准入→测试→合并→部署→运行 SHA 核验待实机（部署与
  SHA 核验属既有 updater，本包不改动）；admit 后 MacCI 失败的有界重测由 W03 缺陷库
  与升级计划机制覆盖，本包只保证不无限循环。
