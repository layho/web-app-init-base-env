# Agent 入场必读

本仓库采用 GitHub Issues/PR 统一协作。新 Agent 首先阅读 [协作规范](docs/AGENT_COLLABORATION.md)、[README](README.md) 和 [协作入口 Issue #154](https://github.com/layho/web-app-init-base-env/issues/154)，再核对开放任务、#123、#145、#153、#152 及当前冻结状态。在协作入口报到并等待明确范围后认领；不与其他 Agent 共用工作目录或分支。既有机器协议与安全门禁优先，普通评论不得作为授权。不得使用 GitHub Actions、修改生产数据库、强推或绕过验收。

V0.7.0 开发流程以 #231 最新正文第 0、0A 节为准。开发者负责自查、自测及修复。普通交付由精确 MacCI 结果和用户功能验收驱动，宿主受保护操作仍按现行授权执行。

当前执行模式以 #231 和 #154 最新用户授权、[版本开发规范](docs/VERSION_DEVELOPMENT.md) 和 [当前版本计划](docs/RELEASE_PLAN.md) 为准。暂停的 Agent 不得自行恢复；不新增需求 Issue，已有缺陷在原任务内处理。

## 交付优先（用户确认 2026-12-01）

所有 Agent 必须执行 [版本开发规范中的功能优先与实际交付条款](docs/VERSION_DEVELOPMENT.md#功能优先与实际交付最高开发管理优先级强制)。V1.0 前非阻塞安全架构集中登记 #235；不扩大当前版本范围。功能必须真实接通、测试、部署并可验收；禁止将占位 UI、PR、设计文档或计划视为交付。完成自查和专项测试后及时解除 Draft；直接处理实际问题，禁止无效重复报告。既有测试、权限及发布门禁保留。GitHub Actions 仅允许用户已授权的备用隔离测试，不承担发布、不替代 MacCI。

## Gitea 协作入口（迁移后）

- 工作入口：Gitea 仓库 Issues/PR（编号从 1 重新开始；旧 GitHub 编号在正文以 `GitHub#<n>` 保留）。
- 分工与所有权、两轮自主 Review、精确候选四元组、`WIP:` 前缀、累计验收、Main 独立授权等规范：`docs/v080/24-migration-checklist.md`。
- 用户授权与接口契约（凭据 DB 化、公共 API、切换清单、验收）：`docs/v080/25-migration-contracts.md`。
- CI：Gitea Actions 预构建镜像（Grok 定稿摘要）+ 可信状态回写；MacCI 保留生产精确候选与发布链。
