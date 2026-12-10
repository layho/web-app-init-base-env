# 公共 Agent Service

Agent Service 独立于应用 Web，保存宿主资源配置、应用登记、来源投递和执行租约。Core 仍负责项目业务任务及交付状态，MacCI 提供正式测试证据，HostOps 执行获准的宿主操作。

## 身份及应用接入

首次隔离运行准备服务账户独占的 `0700` 状态目录和服务账户拥有的 socket 目录。控制凭据采用 `secrets.token_urlsafe(32)` 生成，只写入服务账户所有的 `0600` 文件。服务只保存凭据摘要。所有请求使用 Unix Socket 上的 HTTP，应用凭据绑定一个项目及环境。认证与权限校验和写入在同一个 SQLite 事务内执行。

启动示例中的目录、身份均为隔离环境配置。

```sh
python3 -m deploy.agent_service.server --state /private/tmp/base-agent-demo/state \
  --socket /private/tmp/base-agent-demo/service.sock --host test-host \
  --controller-token-file /private/tmp/base-agent-demo/controller-token
```

- 控制实例调用 `POST /v1/register` 登记 `project, environment, repository`，然后调用 `POST /v1/credential` 配置该应用授权。授权前不会发放应用凭据。授权凭据通过宿主的受控文件路径传递。
- app-init 找到公共 Socket 及目标仓库 `.git/agent-service-token` 后，自动提交实际安装元数据。仓库和环境与宿主登记一致才激活。当前旧安装默认使用 `standalone`。已明确标记的双环境使用实际 `preview` 或 `main`。接入失败保留手动流程。
- 控制实例通过 `POST /v1/source` 绑定 `project, environment, source, kind, location, scope`。GitHub 的 `scope` 为明确允许自动领取的标签。相同仓库与标签的来源只登记一次；预览和正式授权分别管理。明确关联的反馈镜像可用 `POST /v1/source/link` 在读取镜像前登记。
- 应用调用 `POST /v1/events` 投递 `source, event_id, external_id, payload`。同一 ID 同内容重试返回原任务及序号，内容冲突会拒绝。读取 `GET /v1/events`，在消费者完成持久写入后，以 `POST /v1/events/ack` 提交已消费的 `sequence`。重启后可读到未确认记录。消费端按该序号幂等处理。

GitHub poller 仅读取授权标签下仍开放的 Issue，不读取评论作为授权，无发出 GitHub 写操作的路径。成功完整读取后保存游标，异常保留原游标并去重补读。扫描公开仓库时可省略 GitHub 凭据。常驻服务支持 `--github-sources-file`，文件为服务 UID 所有的 `0600` JSON 数组。每项配置绝对路径 `app_token` 和可选 `github_token`。GitHub 成功间隔默认 60 秒。Gitea 成功间隔默认 10 秒，可用 `APP_GITEA_POLL_SECONDS` 设为 5 到 300。Gitea 的 launchd 任务留在原进程里按该间隔轮询，不另建调度器。失败从 60 秒加倍退避，最长 900 秒。

```sh
python3 -m deploy.agent_service.github --socket /private/tmp/base-agent-demo/service.sock \
  --application-token-file /private/tmp/base-agent-demo/app-token
```

## 宿主服务接线

`service/` 提供独立 macOS launchd 与 Linux systemd 服务定义。安装前先走现有 HostOps 可信维护流程，准备专用非管理员账户及服务组，核对批准版本、独立状态目录和 Socket 访问权限。应用仅需受控的 Socket 访问权限及自己的凭据，状态目录与控制凭据都不对应用开放。macOS 需将 plist 中的 `__HOST_ID__` 替换成可信宿主身份，Linux 在配置文件中注入 `BASE_AGENT_HOST_ID`。首次安装和更换运行代需要管理员授权。

随包安装器可固定版本、验证服务健康并恢复上一个已验证的版本。启用某个应用的自动调度前需为其交接任务所有权。

## MacCI 正式回执直连契约

控制实例预先登记 Core 队首的精确候选（仓库、项目、环境、任务、PR、Head、Base、Merge、Tree），为可信 MacCI 进程发放独立项目/环境凭据。应用凭据只能读取及确认本应用回执，提交回执须使用 MacCI 凭据。旧候选的结果保留为历史，消费者仍须核对当前 Core 候选。

隔离验证时，可在 MacCI 私有目录建立 `0600` 的 `agent-service.json`，结构为 `{"owner/repo":{"socket":"/absolute/agent.sock","token_file":"/absolute/macci-token"}}`。配置涉及既有 Runner 仓库规则，启用项目必须先完成调度权交接。已配置项目仅测试 Agent Service 中排队的精确候选。其他项目继续按旧处理。测试结束先写 MacCI 本地持久结果，再同步公共服务及 GitHub。网络未知会保留原测试结果，续投时核对候选，无需重测；两个目的地各自确认。配置和部署新 Runner 走现有可信升级流程。

隔离项目的消费端会用当前回执驱动修复和交付。正式宿主启用路由前需核对项目配置与已交接的调度权。

## Codex 执行及 Ready 契约

`codex.invoke` 在预先登记的独立任务工作区运行 Codex，支持精确会话 ID 恢复、结构化会话事件、显式模型/推理档位和进程组超时清理。独立工作 UID 的认证目录由宿主配置；受控代理只用于提供方请求，工具 Shell 的网络默认关闭。Agent 的回复只提供开发与诊断信息。真正的本地前置检查、正式测试和发布由可信调用方记录。

Core 的 V0.7 调度模式在首次创建隔离账本时绑定。完成开发自查及本地测试后，Ready 操作核对仓库、目标分支、PR、作者和 exact Head，超时后读取 GitHub 状态再决定下一步。Ready 后的正式测试仍以 MacCI 精确回执为准。既有调度账本需要显式交接。

宿主控制实例通过 `/v1/execution/credential` 发放执行实例专用凭据，通过 `/v1/execution/grant` 绑定该实例可访问的项目与环境。隔离应用可以通过 `/v1/execution/automatic` 开启登记 GitHub 来源自动入队，也可以由 Core 明确请求处理某个已收录来源事件。未授权或未配置 Agent 时，新路径不占用执行资源。

`python3 -m deploy.agent_service.executor --watch …` 从宿主领取执行租约，在预置的 `<workspace-root>/<project>/<environment>/<task>` Git 工作区运行。宿主、实例、账户上限在同一事务检查，测试及用户验收不占执行槽。编译、前端或 pytest 失败的当前精确 MacCI 回执会在一个事务内唤醒原 Agent 会话，重复回执及过期候选不会产生新的执行。执行器必须使用独立非生产 UID 和宿主可信启动器，正式路径通过 `--token-fd` 获取凭据。IPC 失败只记录 errno 名称。实际 MacCI 通过、自动部署以及发布仍由 Core/HostOps 处理。

macOS 空闲执行器使用 `deploy/agent_service/macos_executor.py`。root 先在独占临时目录里排他创建副本，核对摘要后用 `/usr/bin/python3 -I` 执行。安装器只接受已核验的公共服务代际。Darwin 会在 setuid 后恢复账户的真实组，因此不能把 setgroups 的返回值当成组成员。有效组不含服务组时走已实测的 ACL 路径：核对 UID/GID 和敏感目录隔离，目录只授予 search，不增加组权限。目录搜索不能替代 socket 写入权。macOS 制品 plist 传入 `--socket-writer _basecodex`；未传入时服务不授予写入权。可信安装器只在现网定义与上一已批准制品一致时迁移该定义，并由 `_baseagent` 在每次 bind 之后只给这个新 socket inode 写入 `user:_basecodex allow write`。该 ACE 不带 file_inherit，锁文件不获得写入权。root 不手工改现网 plist，也不为服务可替换的 socket 重放 ACL。执行器启动器钉住安装器激活的制品摘要；`current`、`known-good` 或迁移后的定义不一致时拒绝安装，运行中摘要变化则停止。安装失败时安装器恢复上一已验证制品及其服务定义。固定安装器入口仍是 `/usr/local/sbin/base-agent-install`。该 PR 保持 Draft；标成 Ready 会发布并重启正在运行的 Agent Service。安装失败会撤销本次授权、注销新服务并保留既有日志。报告里的 `restart_survival.production_service` 固定为 `not-measured`。目录模型在降权后的操作者进程里实测 socket 重建、权限拒绝、对象替换和进程退出后的再次连接；root 不能直接做这项测量，因为 root 可以越过 mode 000 的拒绝。此安装不登记项目、不切换调度权，也不改公共服务的 plist。

已在隔离应用验证 GitHub 任务领取、Codex 本地检查、MacCI 失败后的会话恢复和精确版本交付。跨 Agent 接管要求旧工作区锁已释放。Linux 常驻服务可从宿主重启前的持久记录恢复队列及调度权。

Grok Build 使用 `--vendor grok --grok-home <独立认证目录>` 登记的执行实例。使用 Grok 的 `strict` 沙箱和文件工具许可；本地检查仍由执行器在模型进程之外完成。未取得同一会话的结构化结束事件时，执行器保留租约、按失败路径报告。宿主需先验证该 CLI 版本的沙箱可用性及账户登录状态。

## W03 隔离交付

项目侧运行 `python3 -m deploy.agent_service.project --watch --socket … --token-file … --repository … --workspaces …`。来源事件先准备任务分支，再幂等入队并确认。执行器配置 `--check-command`（必须置于命令末尾），在提交后独立运行项目本地测试，随后登记精确的已检查 HEAD。项目侧使用单独的 GitHub 认证推送任务分支、创建 PR、解除 Draft，并在 GitHub 生成精确合并候选后登记 MacCI。

独立工作进程已有 `runner.py --isolated-root … --repo … --pr …` 路由。私有目录中放置同仓库的 `agent-service.json`，`--isolated-token-fd` 可从受控父进程继承 GitHub 凭据。隔离路径只扫描登记仓库的 Preview。Docker 构建和断网测试采用现有 Runner，完成后同步独立账本及 GitHub。

加上 `--release-state … --deployment-adapter …` 后，项目侧消费精确成功回执，只以快进推进已登记的隔离 Preview，并核对运行 SHA 和功能健康。部署适配器是宿主配置的绝对可执行文件，支持 `deploy <environment> <sha>` 和 `observe <environment>`。健康返回 `{"healthy":true,"sha":"…"}`。隔离应用可在 Web 执行精确验收，项目桥读取持久化记录后推进隔离 Main。正式使用前需接入该应用获准的 HostOps 部署目标。

调度权切换由宿主管理授权调用 `POST /v1/execution/handoff`，绑定项目、环境和预期当前所有者。切换前排空正在执行的任务及尚未交接的已测提交。启用明确所有者后，来源直入队和项目消费端只允许其中一条写入路径。所有者随公共服务重启恢复。已有 HostOps 调度范围应先按既有可信流程停用并交接。

W04 项目级队列保持独立。不同应用可共享执行额度，普通待办按项目轮转，正式失败修复优先。每个项目与环境同一时间只有一项正式候选能够进入 MacCI 和发布。修复候选继续使用原交付位。应用核对实际 Main 运行 SHA 后确认释放，重复发送旧确认或旧候选登记不会重新占位。

### 执行接管与 Web 管理

宿主可在公共服务及执行器配置同一个 `--execution-guards` 绝对目录。目录由宿主服务拥有，工作账号只可通过已授权组打开由公共服务创建的锁文件。启用前先排空旧执行器，确认所有新执行器支持工作区锁。进程异常后，租约逾期且已释放该工作区的内核锁时，任务才能领取下一代租约。提供方报告额度耗尽时，同一账户进入冷却，有权使用其他账户的实例可接管。接管沿用原工作区，原实例的会话 ID 不交给其他实例使用。

项目 HEAD 落后于最新 Preview 时，项目桥会取回精确基线，将任务交回原实例执行 Git 合并和联合回归。文本冲突和合并成功后的回归失败分别作为真实证据交给实例。联合检查通过前不会提交新的正式 MacCI 候选。

配置 `BASE_AGENT_SOCKET` 与 `BASE_AGENT_CONTROLLER_TOKEN_FILE` 后，已登录主站管理员能在「宿主机管理 → Agent 资源池」管理主机并发、账户、实例、应用、来源及授权。应用部署使用自己的 `BASE_AGENT_APP_TOKEN_FILE`，只显示本应用任务、会话和轮询更新的结构化执行日志。指令作为有作用域的任务继续执行，「立即执行」提高待领取任务优先级。隔离 Preview 验收按钮绑定已核对的运行 SHA，项目桥消费一次持久化验收记录并复核运行状态后发布。凭据只能从当前用户拥有的私有绝对路径读取。

应用自己的任务来源、会话与日志位于「系统设置 → Agent 设置」。宿主控制页面和各个管理接口都需要单独的 controller 凭据。服务离线时，已配置可信 HostOps 身份的 controller 仍可查看宿主诊断。

宿主操作员可用 `deploy/agent_service/install.py` 计算部署包摘要。首次可信安装时，将已核验的独立安装器置于宿主受保护路径。通过既有 HostOps 授权配置服务账户、系统服务目录和控制凭据后，由获准操作员执行 `/usr/bin/python3 -I /usr/local/sbin/base-agent-install <候选源码目录> --digest <固定摘要> --host <已登记宿主>`。安装器会分离版本与数据，以已实际通过健康校验的版本作为回滚目标。Linux 使用随包的 systemd 服务，macOS 使用随包的系统 LaunchDaemon。旧调度先排空，按上文的项目/环境所有权接口交接；仅安装公共服务不会切走现有调度。

## GitHub API 共享额度

先在已安装的公共服务中登记各调用方的额度主体。在「宿主机管理 → Agent 资源池」选择「GitHub 额度绑定」，按应用、环境和调用方配置。实际属于同一 GitHub 用户的多个 PAT 绑定同一个用户 ID。GitHub App 安装身份及匿名来源各自登记。只写主体别名，服务账本不存 GitHub 凭据。

完成登记后，才在该调用方的可信运行环境设定 `BASE_GITHUB_BUDGET_ENABLED=true`。应用侧仍使用本应用的 `BASE_AGENT_SOCKET` 和 `BASE_AGENT_APP_TOKEN_FILE`。公共来源轮询用相应应用的登记身份。MacCI 与发布协调器建立既有 `agent-service.json` 的仓库级路由，用各仓库专用 MacCI 凭据取得预算，Standalone MacCI 从已核验的公共服务代际加载客户端。升级协调器使用授权应用的 `upgrade` 绑定。交付及补发回执有预留额度，主额度清零和次级限流均按真实响应冷却。缺少绑定或公共服务时，已开启协调的调用方延后。

可为每个应用配置独占的 `0700` `BASE_GITHUB_READ_CACHE_DIR`。只给任务和反馈的显示类 GET 使用短时去重和 ETag。候选验收、合并、发布、写前核对和反馈出站对账读取实际远端。Web 任务列表只读取本地投影，定期对账由宿主任务推进。系统设置中的 GitHub API 面板读取本地汇总，普通应用只看到本应用统计，主站 controller 可查看所有登记调用方。Git 传输、手工 GitHub CLI、未接线的首次安装及外部自动化不计入应用请求数，差额保留为未知。


### 验证额度在服务重启后仍生效

将应用的 Socket、应用凭据路径和 `BASE_GITHUB_BUDGET_ENABLED=true` 放进安装目录原有的私有 `.env`。基座与派生应用的 Web、同步和更新命令均从部署入口加载应用环境；升级保留安装目录的私有设置。独立运行的项目桥、来源轮询和升级协调器使用各自受保护的服务环境，MacCI Worker、回执投递与发布协调器使用各自服务配置和受信任的仓库路由。配置这些服务时使用已有部署和调度交接流程；应用启用开关不会替宿主 Worker 或发布协调器启用额度。

用系统设置的 GitHub 额度页核对 Web 进程状态。只有本进程启用额度且有 `core`、`feedback` 绑定时，页面才显示已启用。宿主管理页中的登记记录和历史指标仅能证明配置或已经观察到的请求。逐个重启纳入范围的调用方后产生一次已获准的请求，通过 `consumer` 和与真实令牌对应的 `subject` 核对其新增计数及共享冷却。已启用的调用方在服务离线或绑定缺失时延后请求；仍未配置共享服务的应用继续使用兼容路径，页面会显示实际启用状态。


## 多执行器与 DeepSeek / Grok 接入

同一宿主可以并行运行多个执行器实例，它们共用同一签名 Agent Service 代次，但各自具有独立的执行器凭据、provider home 和模型 CLI。Agent Service 的额度冷却按 **账户** 生效：当 `codex-main` 的 Codex 账户进入 `provider_quota` 冷却时，待领取的执行会由其他不在冷却中的账户（`deepseek-main` / `grok-main`）自动领取，无需额外调度器。

- `deepseek-main`：使用 Codex CLI 的 Responses provider 连接 DeepSeek（`model=deepseek-v4-pro`，独立 `codex-home`）。Codex 额度探测不适用于 DeepSeek，启动参数带 `--no-quota`；DeepSeek 的 402/429/insufficient balance 错误会被归类为 `provider_quota` 并触发同一账户冷却。
- `grok-main`：使用 `--vendor grok` 和 Grok CLI 的专用 `GROK_HOME`；Grok 的 rate_limit/quota 错误已归类为 `provider_quota`。Grok 的 `strict` sandbox 在宿主上会解析 `/var/run/docker.sock` 等 runtime socket；当该路径经另一用户（如 Docker Desktop 的 `~/.docker`）解析时会拒绝启动，因此执行器改用 `workspace` profile，并继续通过 `--tools` 白名单、`--disable-web-search`、`--no-subagents` 与禁用 MCP 工具收紧能力；工作区由 Agent Service 隔离。
- 后置检查脚本放在固定代次目录 `/usr/local/libexec/base-agent/<digest>/check.py`（root 0555），执行器用户只读执行；检查脚本与执行器提交都显式传入 `safe.directory=<task checkout>`，因此任务工作区属主为项目用户时仍能安全提交。
- 启动器固定当前 Agent Service 代次，代次移动后会 fail-closed 停止；升级运行时后需以 root 重新执行本工具。

安装（root，先按部署要求准备 root-only 凭据与 provider home）：

```sh
python3 deploy/agent_service/executors.py --instance all --dry-run   # 审核生成的启动器与 plist
python3 deploy/agent_service/executors.py --instance all             # 安装并 bootstrap 三个执行器
```

所需 root-only 文件（`/private/var/db/base-agent-executor/`，0400）：

- `executor-token`、`deepseek-token`、`grok-token`：分别由 `/v1/execution/credential` 为 `codex-main`、`deepseek-main`、`grok-main` 签发；
- `deepseek-api-key`：DeepSeek API Key，启动器以 `DEEPSEEK_API_KEY` 注入执行器进程，不落盘到非 root 目录。

账户、Agent 与授权由控制器 API 注册：`/v1/resources`（account/agent）、`/v1/execution/credential`、`/v1/execution/grant`。DeepSeek/Grok 账户与 Codex 账户相互独立，因此 `provider_quota` 冷却不会阻塞其他账户领取。
