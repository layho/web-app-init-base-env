# App-init 技术规范

本文是基座 App-init 初始化机制的权威技术规范，描述标准初始化流程、派生规则、安全不变量与当前实现状态。规范必须与实际运行代码一致：标注“已实现”的能力有对应代码路径，标注“待接线”的能力是规划目标，不得当作已交付。

## 1. 术语与入口

| 名称 | 说明 |
|---|---|
| 独立入口 | `deploy/app-init/bootstrap.sh`，保存为 `~/bin/app-init` 使用 |
| 内部入口 | `deploy/app-init/app-init` → `deploy/app-init/app_init.py` |
| 应用目录 | `~/Projects/app-init/owner--repo`（旧 `~/Applications/app-init/owner--repo` 兼容） |
| 应用元数据 | 应用目录下 `.app-init.json`（repository/domain/port/label/title/foundation） |
| 基座来源 | 独立入口拉取 GitHub `main` 的公开基座 |

CLI 参数（`app-init`）：

- `--install-deps`：用 Homebrew 补齐缺失依赖。
- `--seed-only`：仅生成并推送应用基座，不安装服务。
- `--github-https`：HTTPS + 浏览器授权初始化仓库（默认 SSH）。
- `--host-preflight`：只读宿主机平台/依赖/磁盘预检，退出码 0 通过、2 缺项。
- `--plan [--repo --domain --title]`：只读生成初始化计划与冲突检测（阶段五）。
- `--control-adapter status|plan|record`：隔离生命周期适配器。

## 2. 标准初始化流程（13 阶段）

每阶段给出实现状态。状态取值：**已实现**（有运行代码）、**部分**（有代码但未完整接通）、**待接线**（规划目标，未交付）。

### 阶段一：App-init 启动及版本检查

- 状态：**部分**。
- 已实现：启动时打印运行基座 SHA（`git rev-parse HEAD`）；`foundation_provenance` 要求基座 checkout 干净并校验 SHA/版本格式。
- 待接线：拉取“最新稳定初始化脚本”并校验脚本/基座制品完整性（当前只拉取公开基座 `main`）；对“已正式验收的基座 Main 版本”的集中校验沿用发布与验收机制，不在 app-init 内重复实现。

### 阶段二：宿主机环境预检

- 状态：**部分**。
- 已实现：`--host-preflight` 读取平台、架构、依赖命令可见性与可用磁盘并输出 JSON；`check_dependencies` 校验 node/npm 版本与 PostgreSQL 工具。
- 待接线：Gitea 连接、Gitea Actions Runner、Cloudflare Tunnel、公共 Agent Service、公共通知服务、HostOps、代理可用性的自动预检尚未在 app-init 内一站式完成；部分能力由各子系统自身的健康接口提供。

### 阶段三：应用信息输入

- 状态：**已实现**（GitHub 现状）/ **部分**（Gitea 目标）。
- 用户只输入：仓库、域名、管理员用户名、管理员密码、仓库 Token。
- 自动派生：Preview 域名（`pre-` 前缀）、安装目录、端口、数据库、launchd 服务名等（见阶段五的计划输出与 `plan_initialization`）。
- 避免重复询问：已通过计划模式和一次性输入收敛。

### 阶段四：权限及凭据预检

- 状态：**部分**。
- 已实现：`require_github_push` 分别支持 GitHub（gh）与 Gitea（REST `permissions.push`，读取 `APP_FORGE_TOKEN`/`APP_GITHUB_FEEDBACK_TOKEN`）校验推送权限；Gitea 安装器默认自动复用宿主私有 Token 文件，不要求用户手动输入；`configure_service_git` 为 HTTPS 模式写入限仓库凭据文件（0600）；Cloudflare 配置校验并复用现有文件。
- 已实现约束：凭据不出现在进程参数与日志；管理员凭据不写入仓库。
- 待接线：对仓库读取/创建/分支写入/Issue/PR 权限的逐项分开验证，以及公共服务的授权复用尚未集中到 app-init；不要求用户重复创建 Token 的合并提示尚未实现。

### 阶段五：初始化计划及冲突检测

- 状态：**已实现**（新增 `--plan` 只读模式）。
- `plan_initialization` 输出：仓库、标题、正式域名、Preview 域名、安装目录、main/preview 端口、数据库名、launchd 服务名、forge provider、复用/新建状态与冲突列表。
- 可观测冲突：新旧目录同时存在、目录已归属其他仓库/域名、端口占用。
- 端口探测三态：`free` / `in-use` / `unknown`（宿主禁止探测时如实记为 unknown，不谎报）。
- 不覆盖其他应用资源：目录归属与端口占用冲突均为阻塞项。

### 阶段六：拉取基座及生成应用

- 状态：**已实现**。
- `seed` / `copy_foundation` 复制基座公共代码与模板，替换仓库/域名/端口/品牌，写 `.app-init.json`、`README.md`、`project_info.json`、`release_notes.json`。
- 新应用隔离：业务模块目录（`app_modules/`、`frontend/src/app-modules/`、`migrations/modules/`）、显式 SDK 注册、基座升级保护自有目录。
- 不复制基座自身的历史任务、测试记录、验收记录、会话与凭据（`project_info.tasks=[]`，不生成 `.env`）。
- 新应用不获得基座全局管理权限。

### 阶段七：本地代码预检

- 状态：**部分**。
- 已实现：`validate_generated_application` 在首次远程推送前静态校验：必要文件存在、Python 语法、绝对/相对本地导入可解析；`sync_rollback_test_fix` 在 main 分支同步部署回滚测试修复。
- 待接线：前端 TypeScript 检查、前端构建、依赖安装、数据库迁移、关键接口测试、CI 工作流合法性与敏感信息扫描尚未在 app-init 内一站式执行（依赖当前由 `manage.sh prepare/verify` 与 CI 承担）。

### 阶段八：Gitea 仓库及 CI 初始化

- 状态：**已实现**（单环境；Runner 由宿主统一安装为全局 runner，分支保护仍由宿主策略维护）。
- 已实现：`_forge_provider` / `_forge_api_base` 依据 `APP_FORGE_PROVIDER`、`APP_FORGE_BASE_URL` 识别 Gitea 传输；`require_github_push` 与 `configure_service_git` 已有 Gitea 分支。
- 已实现：`--gitea` 自动创建仓库、Gitea API 权限/Issues 校验、HTTPS push、为生成应用注入 `APP_FORGE_*`、公网 HTTPS 登录/反馈同步验证。
- 已实现：生成应用包含 `delivery-ci` exact-candidate 工作流、确定性合并模块与应用质量门；初始化时创建 `preview` 分支。新应用 CI 复用宿主全局 `v080-ci-container`/`v080-ci-offline` runner，不再按仓库单独注册。
- 已实测：新应用 PR 由 Gitea Actions 生成 `delivery-ci/exact-candidate` 回执，协调器仅合并回执绑定的精确候选并推进 main，updater 完成部署。
- 不属于 app-init 的宿主职责：runner 进程、容器镜像和 `/ci-exchange` 卷由宿主运维预置；app-init 不创建或升级 runner。

### 阶段九：双环境初始化

- 状态：**待接线**（双环境自动开通尚未交付；当前可用的是单环境初始化）。
- 已实现：`dual_environment.py` 提供纯计划能力（`derive_pre_domain`、`environment_plan`、`register_plan`、`inventory_existing`、`migration_plan`、`apply_plan` 的 dry-run/journal），`port_reservation.py` 提供原子端口预留；均有专项测试。
- 当前事实：主 `app-init` 交互流程仍按单环境（track=main）安装；Preview 环境由基座自身的 `deploy/base-preview.sh` 与 Preview 协调器承担。
- 待接线：把双环境规划接入 app-init 实际开通（独立检出、独立数据库/账号、独立端口、独立 Web 服务、独立会话与凭据、真实迁移与隔离验证）。
- 管理员初始化遵循已交付的凭据 DB 化设计（`app/admin_credentials.py`，`APP_ADMIN_DB_AUTH` 开关），不重新引入废弃认证路径。

### 阶段十：宿主机服务安装

- 状态：**已实现**（单环境）。
- `install_job` 写入 `/Library/LaunchDaemons/<label>.plist` 并 `launchctl bootstrap`；`.db` 为 KeepAlive，`.web` 为 KeepAlive，`.updater` 每 300 秒，`.feedback` 每 60 秒。
- 验证：数据库 `pg_isready`、本机 `/api/version` 运行 SHA、`manage.sh verify`、公网 SHA 与登录，而非仅依据 launchd 注册成功。
- 服务身份为当前用户，日志在应用目录 `logs/`。

### 阶段十一：Cloudflare 域名配置

- 状态：**已实现**（单环境主域名）。
- `map_domain` 只添加当前应用 DNS CNAME 与 Tunnel 回源规则，校验 DNS/回源冲突，不修改其他应用映射。
- 完成条件：本机健康、DNS 解析、HTTPS 访问、Tunnel 回源、登录、会话保持、Origin 白名单与 CSRF 校验由 `verify_public` 实际走公网验证。
- Preview 域名（`pre-` 前缀）路由随双环境开通一并接线。

### 阶段十二：公共 Agent Service 接入与自动化开发运行时

- 状态：**已实现**（单环境；Agent 实例授权仍由应用所有者在基座页面确认）。
- `discover_agent_service` 读取已授权宿主授权文件并调用 `deploy/agent_service/enrollment.discover`，返回 `registered`/`unavailable`/`not_configured` 等状态；不复用时不阻断应用。
- 已实现：应用/Preview 环境注册、专属 Agent 凭据、Gitea 任务来源 `preview-demand` 与标签、来源轮询、每应用 project 桥、每应用精确候选协调器。
- 已实现：`app_automation_install.py` 安装 `preview-poll.<project>`、`project.<project>`、`app-coordinator.<project>` 三套 LaunchDaemon；项目工作区、Gitea forge 凭据和 git credential helper 均按应用隔离。
- 实测链路：反馈 Issue → Agent 执行并 commit → PR → `delivery-ci/exact-candidate` → 协调器推进 preview/main → app updater 部署；hunter 与新建 `automation-app` 均已完成。
- 所有者仍需在基座“智能体/实例授权”中为应用勾选可用执行器；app-init 不绕过该授权。

### 阶段十三：通知服务接入

- 状态：**待接线**。
- 通知中心（订阅矩阵、渠道、投递状态机）已在基座实现；app-init 对新应用的自动注册与事件接入尚未接线。

## 3. 派生规则

- 应用标识：`com.appinit.<sha256(repo).hexdigest()[:12]>`。
- 端口候选：`18000 + int(label 末 12 位十六进制) % 8000`；安装时探测空闲端口（上限 28999）。
- Preview 端口：main 端口 + 1000（`dual_environment.PORT_GAP`）。
- 数据库名（双环境规划）：`<label>_main` / `<label>_preview`。
- Preview 域名：`pre-<正式域名>`。

## 4. 安全不变量

- 明文凭据永不入库、日志、Issue/PR、测试报告；隐藏输入，凭据文件 0600。
- `.env` 必须是运行用户拥有的普通文件，权限 600/400。
- 数据库 socket 目录禁止符号链接、禁止他人可读写。
- 不要求用户重复创建 Token；不把管理员凭据分发给普通应用或 Agent。
- 普通候选代码不获得宿主机执行权限与宿主凭据；HostOps 与受保护维护服务沿用现有授权窗口。

## 5. 当前与目标的切换边界

- 切换前（现行）：GitHub Issues/PR，测试执行由现行 MacCI 承担，旧 MacCI 执行器在切换验证前保留为回滚路径。
- 切换后（目标，尚未上线）：Gitea Issues/PR，Gitea Actions 为唯一 CI 测试执行机制；协调器、updater、publisher 保持现有实现。
- app-init 的 Gitea 传输与权限校验代码已就绪，但全量 Gitea 初始化与 Actions 验证需正式切换授权窗口，见 `docs/v080/24-migration-checklist.md` 与 `docs/v080/25-migration-contracts.md`。
