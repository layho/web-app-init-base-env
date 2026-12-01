# #231 接口核对

核对基线 `09fc3b6f2446a1d16e0e296367aafb9b1d7d419b`。Main、Preview 在启动时一致。#267 已合并。GitHub 实际启用 Preview 删除及非快进更新限制。现有正式交付仍由获准的宿主服务负责。

| 当前实现 | #231 接线及回归 |
| --- | --- |
| `app/control_scheduler/`、`app/control_joint/`、`app/integration_queue.py` 提供调度授权、事件及集成边界 | Core 保留业务权威。公共服务接收来源及交付事件，验证项目隔离、重复乱序及任务所有权。 |
| `deploy/macci/runner.py` 有可信本机结果及 GitHub 投递重试，路由仍受现有仓库配置约束 | 从现有真实终态增加独立投递，绑定候选与运行标识。验证镜像失败不重测、失败回到原会话。 |
| `deploy/macci/merge_preview.py` 有精确测试证据及既有审查、冻结分支，`publish_main.py` 读取基座验收记录 | 新模式复用现有事务和队列。验收候选由队首保护，开发自查后 Ready。验证两种顺序、发布未知和对账。现行保护的迁移须通过可信维护流程。 |
| `app/release_acceptance.py` 仍偏向基座，`app/pr_tracking.py` 派生应用默认 Main，`deploy/app-init/app_init.py` 现有安装为单环境 | 以宿主授权及安装元数据确定 app/repo/env。先兼容单环境，再依据 #233 双环境契约验证派生应用自己的验收与发布。 |
| `scripts/sync_development_tasks.py` 投影 GitHub 任务，`deploy/hostops/` 已有可信宿主操作 | 复用任务投影及可信安装授权。旧调度按范围排空并核对在途任务再交接，验证中断后恢复且无重复领取。 |
| #145、#153、#154、#230 及 #234 含历史独立审查、冻结或角色要求 | #231 第 0、0A 节定义新普通路径。保留历史证据、真实测试、人类授权和受保护宿主操作。#235 深度加固延期至 V1.0。 |

本机 Codex CLI 0.172.0 的隔离只读非交互探针已返回预期响应，并输出 `thread.started`、`item.completed`、`turn.completed` 和用量事件。CLI 提供按会话 ID 恢复。仓库任务会话恢复、编程权限隔离、完整交付暂未实测。本机未发现 Grok CLI。

最终验收使用 #231 的 24 小时稳定性、至少 10 个真实需求闭环（含至少 3 次测试失败修复）、至少两个隔离应用和一次宿主重启。另验证三应用共享以及两个真实 Agent 实例。专项和进程测试独立记录。
