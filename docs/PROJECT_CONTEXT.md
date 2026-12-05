# PROJECT_CONTEXT · 项目架构、决策与边界（版本化恢复索引之一）

本文件由 W04 维护，与 docs/DEV_STATE.json（恢复索引）、docs/PROGRESS.md（真实历史）、
docs/AUTOMATION.md（执行职责与调度）配套。事实来源始终是 GitHub Issues/PR、
MacCI/运行回执与真实 Git 引用；本文件不覆盖权威证据。

## 1. 架构

- 基座 Web（React/TypeScript/Ant Design + FastAPI/SQLAlchemy）：登录/会话/反馈/开发任务/
  发布验收/系统设置/宿主机管理；app/ 为 Core，app_modules 为应用自有模块（模块 SDK 注册）。
- Agent Service（deploy/agent_service，独立受保护安装代际）：任务领取/执行/租约围栏/
  回执/预算/会话；executor 驱动 Codex/Grok CLI。
- MacCI（deploy/macci）：精确候选隔离测试、Preview 合并协调器、Main 发布器、回执投递；
  与 Web 进程分别安装，普通交付只认正式回执与用户功能验收。
- HostOps（deploy/hostops）：宿主心跳、只读诊断、受控任务、Preview 观察者。
- 受保护维护服务（deploy/app-init/maintenance.py，W09）：一次授权的固定白名单维护与
  凭据槽位后端（root LaunchDaemon，peer 身份+策略+事务账本）。
- PostgreSQL 每应用独立实例；Cloudflare Tunnel 提供公网 HTTPS。

## 2. 关键决策（历史决策以 #231/#154/#279 为准）

- 普通交付仅两个业务判断：正式 MacCI 回执 + 用户功能验收；无独立 AI Review、无第二套
  CI/调度/审批。责任 Agent 自查、自测、自修复。
- 精确候选（head/base/merge/tree）与执行身份绑定；本地证据不替代正式回执。
- Quality Guard：统一平台适配（W01）、Verify 可信规则（W02）、缺陷库与止损（W03）、
  会话持久化（W04）；规则快照从已批准 base 解析，候选不能自改规则。
- 授权整改（#306 P0）：一次 OS 授权后已批准维护不依赖 sudo 缓存；三类 PAT 经可信入口；
  五轮冻结约束以 #279 为唯一索引。
- 版本发布：preview 自动部署 → 用户验收 → 发布器按精确验收单发布 main；基线变更的过期
  验收单由发布器以 [BASE_SUPERSEDED] 标记关闭并允许重新授权（#336）。

## 3. 边界

- 禁止：修改生产数据库/网络、伪造证据、强制合并、绕过必要授权、凭据入 Git/日志。
- V1.0 #235 深度安全不提前；W13/W14 条件范围以 #310/#311 核销为准。
- 派生应用仅继承公共基座，凭据/环境按 project/env 隔离；同 UID 无 OS 级隔离。
