# App-init 技术规范

本文是基座 App-init 初始化机制的权威技术规范，描述标准初始化流程、派生规则、安全不变量与当前实现状态。规范必须与实际运行代码一致：标注“已实现”的能力有对应代码路径，标注“待接线”的能力是规划目标，不得当作已交付。

## 1. 术语与入口

| 名称 | 说明 |
|---|---|
| 独立入口 | `deploy/app-init/bootstrap.sh`，保存为 `~/bin/app-init` 使用 |
| 内部入口 | `deploy/app-init/app-init` → `deploy/app-init/app_init.py` |
| 应用目录 | `~/Projects/app-init/owner--repo`（旧 `~/Applications/app-init/owner--repo` 兼容） |
| 应用元数据 | Main checkout 的 `.app-init.json`，含来源 SHA 与 Main/Preview 派生配置 |
| 基座来源 | 当前 Gitea 正式基座 `main`；旧 GitHub 路径仅兼容 |

CLI 参数（`app-init`）：

- `--install-deps`：用 Homebrew 补齐缺失依赖。
- `--seed-only`：仅生成并推送应用基座，不安装服务。
- `--github-https`：HTTPS + 浏览器授权初始化仓库（默认 SSH）。
- `--host-preflight`：只读宿主机平台/依赖/磁盘预检，退出码 0 通过、2 缺项。
- `--plan [--repo --domain --title]`：只读生成初始化计划与冲突检测（阶段五）。
- `--uninstall --repo OWNER/REPO`：只读输出应用资源卸载计划；执行需提交匹配计划 SHA 和精确仓库确认。`--purge-data` 还需输入 `DELETE OWNER/REPO`；远程仓库始终保留。
- `--restore-lifecycle --repo OWNER/REPO --confirm-repository OWNER/REPO`：仅在卸载中断且公共注册尚未注销时，通过 Agent Service 与调度器接口恢复已隔离的自动化。
- `--control-adapter status|plan|record`：隔离生命周期适配器。

应用安装/恢复/卸载使用同一 `.host-resources/applications/<owner--repo>.json` 持久资源清单和原子状态 journal。服务及外部资源只有在清单身份、实际 plist/API 内容和所有权核验匹配时才可清理；普通卸载保留应用数据和凭据。公共服务及本机 Cloudflare 凭据属于共享资源，永不由应用卸载删除。Generation-bound scheduler/Agent Service 接口已进入 #513 候选（Gitea PR #238/#237）；在这些接口进入实际 Preview runtime 前，当前已安装公共服务仍不能完成代次绑定注销，app-init 不得回退到旧接口，必须在停服或删除前失败关闭。先 dry-run，不能手改调度器 registry 或授权文件。

## 1.1 公共及宿主资源生命周期对应关系

本表区分“候选代码契约”和“当前实际部署”。安装/恢复/卸载必须共用同一应用资源清单及 journal。公共 registry、授权文件和 Agent 数据库只允许其所属服务通过受控接口写入。候选尚未部署前，不得按表中接口标记实机验收通过。

| 资源 | 注册/创建入口 | 查询及身份核验 | 注销/排空/恢复 | 当前缺口 |
|---|---|---|---|---|
| 基座升级调度 | 候选 `enroll_foundation_scheduler` → `upgrade_scheduler.py lifecycle register/status/quiesce/drain/unregister/restore` | 完整 app_id/provider/canonical Forge/repository/Main 环境身份；服务分配 generation；按 registration UUID 查询恢复 | 每个阶段持久 operation UUID；同阶段重试复用 ID；restore 确认后归档旧轮次并为下一轮分配新 ID；quiesce fence、排空在途动作、unregister 后撤销精确代次授权 | PR #238 SHA `7ac51a1f8d4f1976c0054fce6a9019451ffa1b73` 的 Actions #614 通过；PR 仍 Draft、未部署 Preview，当前实际 runtime 不提供此契约 |
| 自动合并授权 | scheduler lifecycle `register --mode create` 建立代次授权 | 绑定 scheduler registration identity + generation | scheduler lifecycle unregister 原子撤销并返回 `authorization.auto_merge=revoked` | 不直接读写授权文件；功能随 PR #238 候选，未部署前实机注销未验收 |
| Agent 应用 | 候选 `/v1/application/lifecycle/register|credential|status|quiesce|drain|unregister|restore` 与 `/v1/enroll` | controller 注册；专属应用凭据核对 identity + generation；失响应按 registration UUID 查询 | quiesce 阻断来源摄取和领取、保留已停止任务历史；drain 等待 lease/candidate；unregister 删除专属授权并 tombstone；restore 仅 tombstone 前恢复 | PR #237 SHA `6b048b28d2eff8f79023c2a02ee607200696ad1d` 的 Actions #610 通过；PR 仍 Draft、未部署 Preview，当前实际 runtime 仍是旧接口 |
| Agent 任务来源 | 候选 generation-bound `/v1/application/lifecycle/source` | identity + generation + 稳定 operation UUID；拒绝旧代次和重复 UUID 负载变更 | quiesce 禁止新增写入；unregister 由 Agent Service 原子注销 source/cursor/binding；恢复仅通过 lifecycle restore | 不调用旧 `/v1/source`/`source/control` 作为代次生命周期回退；以 PR #237 Preview 部署为实机验收前提 |
| 应用自动化服务 | `app_automation_install.py` 安装 poll/project/coordinator LaunchDaemon | `launchctl print` 加核验 plist 的 label、程序路径、repository、project、environment | 停止与删除精确 label/plist；恢复从同一已核验 plist/bootstrap；任务排空后才停止可能持有执行工作的协调器 | 没有与 Agent 源登记联合的 quiesce 状态；由 app-init journal 编排 |
| Gitea 需求标签 | `register_app_source` 创建 `preview-demand` | 精确 repository/name 查询并比较颜色与 description | 仅删除由本应用清单确认创建且内容未改变的标签；已有外部标签保留 | Gitea 标签本身无应用代次；共享或外部标签不能被删除 |
| Cloudflare DNS/Tunnel | `map_domain` 创建精确 hostname、zone、tunnel、service 映射 | 按账户/zone/tunnel/hostname 与目标值读取；不按模糊名称匹配 | 仅当登记值和当前远端值仍一致时删除；按原值恢复 | 未知所有权、默认 ingress、共享 Tunnel 与 DNS 凭据必须保留 |
| Main/Preview 服务、数据库、端口 | `deploy`、`install_job`、`port_reservation` | 精确 LaunchDaemon label/plist、port reservation 的 app label/environment、实际进程及 health check | 交互式 sudo 停止并移除登记服务；精确释放端口；普通卸载保留数据库/源码 | 服务资源由 manifest/journal；不能只按 launchd 名称或端口占用推断所有权 |
| 应用目录及凭据 | 初始化创建并写入同一资源清单 | 对路径逐级校验 owner/type/mode/no-symlink，凭据单独验证用途与身份 | 普通卸载保留；彻底卸载仅删除清单明确授权的应用专属路径和凭据；远程仓库始终保留 | 公共 Cloudflare、Gitea、Agent Controller、HostOps 凭据绝不属于单应用清理范围 |

卸载编排顺序：先通过公共接口对 scheduler 与 Agent 设置 fence；等待或按现有策略停止/排空本应用在途工作和候选；确认两项公共状态均 drained；再按各自 operation UUID 注销 Agent/source/scheduler/grants 并核实凭据撤销；之后才停止/删除应用服务，最后按普通/彻底模式处理本地资源。任一步异常须保留 fence 和 journal，按原 registration/request UUID 查询状态后续跑；重新初始化使用新 generation，不继承旧注册与授权。app-init 不直接写共享登记。

## 2. 标准初始化流程（13 阶段）

每阶段给出实现状态。状态取值：**已实现**（有运行代码）、**部分**（有代码但未完整接通）、**待接线**（规划目标，未交付）。

### 阶段一：App-init 启动及版本检查

- 状态：**部分**。
- 已实现：启动时打印运行基座 SHA（`git rev-parse HEAD`）；`foundation_provenance` 要求基座 checkout 干净并校验 SHA/版本格式。
- 待接线：入口仍按当前稳定基座 `main` 获取脚本，尚未独立校验下载脚本的制品摘要；正式验收与来源 SHA 仍依赖基座既有机制。

### 阶段二：宿主机环境预检

- 状态：**部分**。
- 已实现：`--host-preflight` 读取平台、架构、依赖命令可见性与可用磁盘并输出 JSON；`check_dependencies` 校验 node/npm 版本与 PostgreSQL 工具。
- Gitea API/Git 仓库读写、Cloudflare 两域名映射冲突、Main/Preview 端口和已存在 app 目录在写入前核对；Runner、Agent Service、Tunnel 健康状态由各自接口核验，不由 app-init 启动或重启共享服务。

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

- 状态：**已实现**（Runner 由宿主统一安装为全局 runner，分支保护仍由宿主策略维护）。
- 已实现：`_forge_provider` / `_forge_api_base` 依据 `APP_FORGE_PROVIDER`、`APP_FORGE_BASE_URL` 识别 Gitea 传输；`require_github_push` 与 `configure_service_git` 已有 Gitea 分支。
- 已实现：`--gitea` 自动创建仓库、校验 push 权限、Gitea Issues API、HTTPS push、为生成应用注入 `APP_FORGE_*`，并初始化 `main`/`preview` 两个分支。
- 已实现：生成应用包含 `delivery-ci` exact-candidate 工作流、确定性合并模块与应用质量门；初始化时创建 `preview` 分支。新应用 CI 复用宿主全局 `v080-ci-container`/`v080-ci-offline` runner，不再按仓库单独注册。
- 应用 PR 由 Gitea Actions 生成 `delivery-ci/exact-candidate` 精确回执；已安装的应用协调器只合并回执绑定的候选，再由对应分支 updater 部署。
- 不属于 app-init 的宿主职责：runner 进程、容器镜像和 `/ci-exchange` 卷由宿主运维预置；app-init 不创建或升级 runner。

### 阶段九：双环境初始化

- 状态：**已接入现有部署路径**（实机证据单独记录）。
- 已实现：`dual_environment.py` 提供纯计划能力（`derive_pre_domain`、`environment_plan`、`register_plan`、`inventory_existing`、`migration_plan`、`apply_plan` 的 dry-run/journal），`port_reservation.py` 提供原子端口预留；均有专项测试。
- 主流程分别检出应用仓库 `main`/`preview`，按 Main 端口与 `PORT_GAP` 推导端口对，并调用现有 `deploy()`。每个 checkout 建立独立 `.postgres` cluster、socket、`.env`、launchd label 和 updater 分支环境。
- 普通应用 Preview 的 `prepare` 进程及 Web/Updater/Feedback LaunchDaemon 使用经范围校验的 `APP_INIT_PORT`，值来自 Preview 资源登记；Main 继续使用生成时的 Main 端口，基座 Preview 继续使用专属 `.base-preview.env` 端口。旧 Preview plist 仅在其余字段完全匹配时自动升级补入该端口。
- 幂等重跑沿用 `.app-init.json` 记录的端口/域名，保留密码和数据；`logs/app-init-progress.json` 记录阶段、结果及 SHA。
- 管理员初始化遵循已交付的凭据 DB 化设计（`app/admin_credentials.py`，`APP_ADMIN_DB_AUTH` 开关），不重新引入废弃认证路径。

### 阶段十：宿主机服务安装

- 状态：**已接入现有服务定义**（Main/Preview 分别注册）。
- `install_job` 写入 `/Library/LaunchDaemons/<label>.plist` 并 `launchctl bootstrap`；`.db` 为 KeepAlive，`.web` 为 KeepAlive，`.updater` 每 300 秒，`.feedback` 每 60 秒。
- 验证：数据库 `pg_isready`、本机 `/api/version` 运行 SHA、`manage.sh verify`、公网 SHA 与登录，而非仅依据 launchd 注册成功。
- 服务身份为当前用户，日志在应用目录 `logs/`。

### 阶段十一：Cloudflare 域名配置

- 状态：**已接入**（Main 与 `pre-` Preview 分别映射）。
- `map_domain` 只添加当前应用 DNS CNAME 与 Tunnel 回源规则，校验 DNS/回源冲突，不修改其他应用映射。
- 完成条件：本机健康、DNS 解析、HTTPS 访问、Tunnel 回源、登录、会话保持、Origin 白名单与 CSRF 校验由 `verify_public` 实际走公网验证。

### 阶段十二：公共 Agent Service 接入与自动化开发运行时

- 状态：**按应用接入**（Agent 实例授权仍由应用所有者在基座页面确认）。
- `discover_agent_service` 读取已授权宿主授权文件并调用 `deploy/agent_service/enrollment.discover`，返回 `registered`/`unavailable`/`not_configured` 等状态；不复用时不阻断应用。
- 现有运行时已实现：应用/Preview 环境注册、专属 Agent 凭据、Gitea 任务来源 `preview-demand` 与标签、来源轮询、每应用 project 桥、每应用精确候选协调器。#513 候选改为 generation-bound lifecycle 注册/来源接口；在 PR #237 Preview 部署前，不能把该候选的生命周期接口称为运行时已验收。
- 已实现：`app_automation_install.py` 安装 `preview-poll.<project>`、`project.<project>`、`app-coordinator.<project>` 三套 LaunchDaemon；项目工作区、Gitea forge 凭据和 git credential helper 均按应用隔离。
- 实测链路：反馈 Issue → Agent 执行并 commit → PR → `delivery-ci/exact-candidate` → 协调器推进 preview/main → app updater 部署；hunter 与新建 `automation-app` 均已完成。
- 所有者仍需在基座“智能体/实例授权”中为应用勾选可用执行器；app-init 不绕过该授权。

### 阶段十三：通知服务接入

- 状态：复用应用已有反馈/通知机制；不能访问时在报告中标明未接入，不得伪造成功。
- 通知中心（订阅矩阵、渠道、投递状态机）已在基座实现；app-init 对新应用的自动注册与事件接入尚未接线。

## 3. 派生规则

- 应用标识：`com.appinit.<sha256(repo).hexdigest()[:12]>`。
- 端口候选：`18000 + int(label 末 12 位十六进制) % 8000`；安装时探测空闲端口（上限 28999）。
- Preview 端口：main 端口 + 1000（`dual_environment.PORT_GAP`）。
- PostgreSQL：Main/Preview 各自使用 checkout 内独立 `.postgres` cluster 与私有 socket；不共享数据库文件。
- Preview 域名：`pre-<正式域名>`。

## 4. 安全不变量

- 明文凭据永不入库、日志、Issue/PR、测试报告；隐藏输入，凭据文件 0600。
- `.env` 必须是运行用户拥有的普通文件，权限 600/400。
- 数据库 socket 目录禁止符号链接、禁止他人可读写。
- 不要求用户重复创建 Token；不把管理员凭据分发给普通应用或 Agent。
- 普通候选代码不获得宿主机执行权限与宿主凭据；HostOps 与受保护维护服务沿用现有授权窗口。

## 5. 当前交付边界

- 本机当前 Gitea 是代码、Actions、Runner 与 Preview 交付权威来源；GitHub 只记录需求和结果。
- app-init 不安装/升级 Runner，不部署基座 Main，不修改 Grok 管理的公共升级调度器核心。
- 未完成真实应用、浏览器登录、Gitea 精确回执及运行 SHA 核验的项目不得标为验收通过。
