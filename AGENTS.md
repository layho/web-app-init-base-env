# Agent 入场必读

## 协作入口（区分切换前/后）

- **切换前（现行）**：GitHub Issues/PR 协作；测试执行由现行 MacCI 承担；协调器、updater、publisher 与回执保持现状。
- **切换后（目标，尚未上线）**：Gitea Issues/PR 协作；Gitea Actions 为**唯一 CI 测试执行机制**；协调器、updater、publisher 保持现有实现；旧 MacCI 执行器在正式切换验证通过前保留为回滚路径，通过后停用。
- **编号**：迁移后新编号由平台**实际分配**，不假定从 1 开始；映射在首批 Issue 创建后回填，过渡期以 `GitHub#<n>` 引用旧记录。
- 统一权威清单：[迁移清单](docs/v080/24-migration-checklist.md)（G0–G13、归档清单、编号映射）；用户授权与接口契约：[迁移契约](docs/v080/25-migration-contracts.md)。
- 应用初始化统一标准：[操作指南](docs/APP_INIT_GUIDE.md)、[技术规范](docs/APP_INIT_SPEC.md)、[测试与验收标准](docs/APP_INIT_ACCEPTANCE.md)、[异常诊断与卸载](docs/APP_INIT_TROUBLESHOOTING.md)。

## 开发规则（用户确认）

- 所有 Agent 必须执行 [版本开发规范中的功能优先与实际交付条款](docs/VERSION_DEVELOPMENT.md)；功能必须真实接通、测试、部署并可验收；禁止将占位 UI、PR、设计文档或计划视为交付。
- 不新增需求 Issue，已有缺陷在原任务内处理；暂停的 Agent 不得自行恢复。
- 既有测试、权限与发布门禁保留；不得修改生产数据库、强推或绕过验收。
- 两轮自主 Review（不启动独立审查子 Agent）；未完成 PR 使用 `WIP:` 前缀（服务端 `draft` 为准）。
- 当前执行模式以用户最新授权、[版本开发规范](docs/VERSION_DEVELOPMENT.md) 与 [当前版本计划](docs/RELEASE_PLAN.md) 为准。

## 交付优先（用户确认 2026-12-01）

生产宿主操作仍需现行授权窗口；验收必须使用真实运行 SHA、真实浏览器证据与授权主体。缺证据不得标记完成。

## 完成状态（用户确认 2026-12-10）

主任务完成 ≠ 子任务完成 ≠ PR 合并 ≠ CI 通过 ≠ 部署成功。

只有主任务的全部验收条件都满足，才允许标记主任务完成。存在未验证事项时，必须保留未完成状态和执行检查点。
