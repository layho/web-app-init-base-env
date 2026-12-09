# AUTOMATION · 执行职责、调度配置与恢复操作（版本化恢复索引之一）

本文件登记自动化入口与恢复操作；期望配置与实际运行以宿主对账为准，不编造心跳/下次执行时间。

## 1. 执行职责

- 开发执行：Agent Service（部署/agent_service）按来源标签领取 Issue → 任务/PR/精确候选 →
  正式 MacCI → Preview 自动部署 → 用户验收 → Main 发布；责任 Agent 自查自修复。
- 测试执行：Gitea Actions `delivery-ci` 写入 `delivery-ci/exact-candidate`。旧 MacCI 执行器
  `com.layho.macci` 已移出默认服务列表，plist 与运行代次保留作回滚。
- 发布执行：Main 发布器只按 OWNER 精确验收单发布；基线变更过期单以 [BASE_SUPERSEDED]
  标记关闭（#336）。部署状态回执只重试 `macmini/deployment-v1` 与部署失败任务，不补发测试状态。
- 维护执行：受保护维护服务（com.layho.base-maintenance，W09）固定白名单 + 一次授权；
  日常维护不依赖 sudo 缓存。

## 2. 调度配置（宿主 launchd，按标签对账）

| 逻辑任务 | launchd 标签 | 频率/触发 | 最近核验 |
|---|---|---|---|
| Agent poll/bridge/executor | com.layho.base-agent 系列 | 轮询+事件 | 以宿主对账为准 |
| 旧测试执行器 | com.layho.macci | 未加载；保持禁用 | 不参与交付；plist 保留作回滚 |
| Preview 合并协调器 | com.layho.delivery.preview-merge | 60s，RunAtLoad | 旧名 com.layho.macci-preview-merge 已停用 |
| Main 发布器 | com.layho.delivery.main-publish | 60s，RunAtLoad | 只发布已有合法验收；旧名 com.layho.macci-main-publish 已停用 |
| 部署状态回执 | com.layho.delivery.receipts | 60s，RunAtLoad | 只重试部署状态和失败任务；旧名 com.layho.macci-receipt-delivery 已停用 |
| Preview updater | com.layho.basepreview.updater | 300s | 2026-12-05 DEPLOY_OK 4eca4b25 |
| 反馈同步 | com.layho.basepreview.feedback | 60s | 以宿主对账为准 |
| Preview 观察者 | com.layho.basepreview.observer | 轮询 | 以宿主对账为准 |
| 宿主维护 | com.layho.base-maintenance | RunAtLoad/KeepAlive | W16 实机验证 |

## 3. 平台侧旧定时任务（迁移依据，#124）

- 旧基座定时任务 ID `6b02532e88d08191a57338be75fa8937`（每小时，2026-11-24 停用）；
- Office Panel 任务当时启用；基座/爬虫/TI Hunter/ERP 停用。不得重复调度；
  新入口为 §2 的 launchd 任务与 Agent Service。

## 4. 恢复操作

1. `python3 scripts/recover_context.py`：读取本文件族 + 真实 main/preview + 开放 Issue/PR
  与本地 HEAD，输出恢复清单（不联网写、不读凭据）。
2. 工作树：独立 worktree，分支按包命名 `codex/v080-*`；不得共用他人分支/目录。
3. 现场验收：登录预览 → 更新记录 → 验收通过 → 确认发布；由发布器发布 main 后核对运行 SHA。
4. 宿主故障：先只读诊断（maintenance diagnose / launchctl print），再按授权执行固定动作。
