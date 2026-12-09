# Web App Init Base Env

面向 macOS 的 Web 应用初始化与持续交付基座。将空仓库初始化为独立运行、可登录、可反馈、可升级的 Web 应用。技术栈为 React、TypeScript、Ant Design、FastAPI、PostgreSQL。

## 版本与功能

已发布基线、代码交付和实际运行 SHA 以 Gitea `main` / `preview` 与 Mac mini 为准；GitHub 用于需求登记及交接。发布计划记录版本范围，本文描述仓库里已经能运行和阅读的能力。

V0.8.0 开发进行中（macOS 优先，Linux 宿主延期；CI 以 Gitea Actions 为唯一测试执行机制，旧 MacCI 执行器仅作切换前回滚保障）。当前交付状态、已验证与待授权验证项见 [支持矩阵](docs/v080/17-support-matrix.md) 与 [发布计划](docs/RELEASE_PLAN.md)。需要宿主授权的真实验收步骤见 [授权窗口手册](docs/v080/18-authorized-window-runbook.md)。MacCI 回执、实机能力和公网运行 SHA 缺环境时记为未验证，不用本机测试代替。

| 能力 | 使用方式 |
|---|---|
| 应用初始化 | app-init 创建独立应用、数据库、端口、域名、登录及后台服务 |
| 开发任务 | 站内反馈同步 Gitea Issues；任务看板追踪 PR、测试及交付 |
| 手动干预 | 任务看板立即测试、请求安全合并、冲突修复及 Draft 操作；实际结果以回执为准 |
| 版本发布 | 基座 preview/main 双通道、精确候选测试、审查、冻结及发布 |
| 运维 | 运行诊断、版本记录、更新检查、手动部署、失败回退 |
| HostOps | 认证宿主心跳、只读诊断、受控任务与审计；非任意远程 Shell |
| V0.5.0 候选新增 | 模块 SDK 和升级所有权保护、持久化集成队列、执行恢复及宿主回执诊断；须完成候选及实机验证 |
| V0.8.0 新增 | 公共 Agent 服务（多 Agent 资源池、执行租约、会话索引与公开事件流、跨会话接管）；宿主特权维护服务（root 守护进程、一次授权、策略/账本/审计、运行时切换与回滚、可信凭据独立入口）；双环境规划与实际开通（端口原子预留、日志化 apply、备份恢复）；公共通知（事件/订阅/站内/外部渠道、投递状态机与代次绑定）；网络中心（真实消费者双路径探测、历史与有界复测）；质量护栏（Verify 规则快照、缺陷库止损、属性/差异/E2E 与运行时规则） |

## 架构与支持范围

- Core：登录、会话、反馈、开发交付、运维和公共 UI。
- APP Modules：应用自有代码与路由，通过显式 SDK 注册；升级时保护自有目录。
- 交付机制：Gitea Actions 执行精确候选测试并回写可信状态；协调器（preview 合并）、updater（Preview 部署）、publisher（Main 发布）与回执保持现有实现；旧 MacCI 执行器在切换验证前保留为回滚路径。
- API 性能：普通任务、更新、部署状态与版本读取使用本地身份绑定快照；Forge/Git 投影由现有后台同步 worker 计算。同步失败时保留旧数据并标记过期，验收写操作仍执行实时精确核验。诊断与恢复见 [API 同步与性能诊断](docs/API_PERFORMANCE.md)。
- PostgreSQL：每个应用独立实例；模块可显式使用独立数据库角色。模块仍是同进程可信代码，不是沙箱。
- Cloudflare Tunnel：为本机回源提供 HTTPS 入口。
- 当前安装与服务管理支持 macOS；Linux app-init 属于后续版本，未交付。

## 使用前准备

| 何时使用 | 准备什么 | 去哪里获取或输入 |
|---|---|---|
| 每个新项目 | 空仓库，启用 Issues；一个有推送权限的账号 | 创建仓库时跳过 README、许可证和 .gitignore。输入 `owner/repo` 后按提示授权首次推送。切换前使用 GitHub，切换后目标为 Gitea。 |
| 每个新项目 | 一个限该仓库的写权限 Token | GitHub 使用细粒度 Token（Repository permissions 选 Issues 读写、Contents 只读）；Gitea 使用 `APP_FORGE_TOKEN`（切换后目标）。生成后在终端隐藏输入。 |
| 每个新项目 | 应用子域名、管理员用户名和新密码 | 选该 DNS 区域下可用的子域名。自行设置应用密码（12–256 个字符），用于网站登录。 |
| 每台 Mac 首次配置 | Cloudflare Account ID、Zone ID、Tunnel ID 和 API Token | 域名概览的 API 区域可复制前两个 ID。Tunnel ID 取自这台 Mac 正在运行的远程管理隧道。令牌授予指定域名 DNS Edit，以及隧道所在账户的 Cloudflare One Connector: cloudflared Edit。已有本机配置会自动复用。 |
| 安装系统服务时 | 当前 Mac 管理员的登录密码 | 在终端看到 sudo 的 `Password:` 时输入，输入过程中屏幕无回显。 |

Cloudflare 的连接器运行令牌供 `cloudflared` 服务连接隧道。初始化程序提示的 Cloudflare API Token 用于编辑域名记录和回源规则。密码和令牌仅在本机交互输入。完整操作流程以 [App-init 操作指南](docs/APP_INIT_GUIDE.md) 为准。 [GitHub 令牌说明](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens) · [Cloudflare 隧道说明](https://developers.cloudflare.com/tunnel/get-started/)

## 快速开始：创建新应用

下载 [独立 app-init 脚本](https://raw.githubusercontent.com/layho/web-app-init-base-env/main/deploy/app-init/bootstrap.sh)，保存为 `~/bin/app-init`，检查来源后运行：

```bash
bash ~/bin/app-init
```

准备空仓库、域名及目标 Mac 上的 Cloudflare Tunnel。脚本检查网络和权限（切换前 GitHub，切换后目标 Gitea），需要时提示代理及浏览器授权；输入管理员及仓库凭据。安装路径默认 `~/Projects/app-init/owner--repo`，旧安装路径继续保留。支持 Apple Silicon 与 Intel Mac，Python 3.10+、Node.js/npm、PostgreSQL 工具及所需系统服务。执行任何写入前可先只读生成计划并做冲突检测：`bash deploy/app-init/app-init --plan --repo OWNER/REPO --domain 域名`。卸载也必须先查看按应用资源登记生成的计划：`bash deploy/app-init/app-init --gitea --uninstall --repo OWNER/REPO`；此命令默认为 dry-run。卸载先要求公共调度与 Agent 服务按应用身份/环境/代次隔离并排空工作，再撤销精确授权和处理本机服务；状态不确定时保留服务及恢复 journal，不直接编辑共享登记或授权文件。普通卸载保留源码、数据库与应用凭据，彻底卸载需显式确认本机删除范围，远程仓库始终保留。详细操作见 [App-init 操作指南](docs/APP_INIT_GUIDE.md)、[技术规范](docs/APP_INIT_SPEC.md)、[验收标准](docs/APP_INIT_ACCEPTANCE.md) 与 [异常恢复](docs/APP_INIT_TROUBLESHOOTING.md)，安装参数与权限见 [macOS 安装说明](deploy/app-init/README.md)。

新应用跟踪自己的 main；五分钟更新器及网页手动更新使用同一交付机制。检查更新只读，不等于部署。

## 基座自身验收站

仅用于基座候选，不用 app-init 覆盖安装本仓库或正式业务应用。在已审核的候选上首次部署（普通 Mac 用户）：

```bash
cd ~
git clone --branch preview --single-branch git@github.com:layho/web-app-init-base-env.git web-app-init-base-env-preview
cd ~/web-app-init-base-env-preview
bash deploy/base-preview.sh --install-deps
```

复用本机 Cloudflare 配置；独立端口、PostgreSQL 数据目录、Unix socket 和 com.layho.basepreview 服务标签。公网入口 https://base.layho.com。端口或域名冲突须停止核查，不自动替换其他应用。已有站点补验：

```bash
cd ~/web-app-init-base-env-preview
bash deploy/base-preview.sh --verify
```

部署后由更新器跟踪 origin/preview，避免人工 git pull。preview 不推送给下游项目。基座为公开仓库，反馈勿包含秘密。

## 开发、测试及正式发布

1. 固定一个活动版本、任务范围和唯一候选；开发集中提交，Draft 不代表发布授权。
2. 对精确 Head/Base/Merge/Tree 执行隔离测试：切换前由现行 MacCI 执行并核对回执；切换后（目标，尚未上线）由 Gitea Actions 预构建镜像执行并核对可信状态与四元组。
3. Ready 后仍需可信审查、现有冻结门禁和精确测试证据。preview 集成与部署分别核实。
4. 按发布规范验收、推进 main、核对运行 SHA；业务应用随后通过正式基座升级机制接收更新。

未完成 PR 必须使用 `WIP:` 前缀；自动送测与合并以服务端 `draft` 字段与可信状态为准。禁止修改生产数据库；CI 不再使用 GitHub Actions。

参见 [版本开发规范](docs/VERSION_DEVELOPMENT.md)、[版本计划](docs/RELEASE_PLAN.md)、[preview 协调器](deploy/macci/PREVIEW-MERGE.md)、[main 发布器](deploy/macci/MAIN-PUBLISH.md)。

## 交付与验收机制（V0.8.0 现行）

- 开发经 Issue/PR（两轮自主 Review；未完成 PR 用 `WIP:` 前缀）；精确候选为 head/base 双亲确定性合成，断言语义四元组 Head/Base/Merge/Tree。
- CI：**切换前**由现行 MacCI 执行精确候选测试并核对回执；**切换后（目标，尚未上线）**由 Gitea Actions 预构建镜像执行离线全量测试并回写可信状态（run/job/四元组），旧 MacCI 执行器仅作回滚保障。失败/旧候选/伪造状态一律拒绝。
- 自动合并 → Preview 部署（核对运行 SHA 与健康）→ 累计验收（真实浏览器与证据）→ Main 独立授权发布；不双写、不强推。
- 详见 [迁移清单](docs/v080/24-migration-checklist.md)、[迁移契约](docs/v080/25-migration-contracts.md)、[集成队列](docs/v050-integration-queue.md)（历史机制）。

## 应用模块开发及基座升级

业务模块使用 app_modules/、frontend/src/app-modules/、migrations/modules/ 等应用自有目录；基座升级不覆盖既有模块文件。后端显式注册路由，使用独立命名空间、精确依赖声明和独立 PostgreSQL 角色。角色名称检查并非真实 ACL 验证；数据库权限由部署方独立配置。共享 Python 进程不支持互不兼容的依赖版本。

- [后端模块 SDK](docs/BACKEND_MODULE_SDK.md)
- [前端模块 SDK](docs/FRONTEND_MODULE_SDK.md)
- [前端 React 模块宿主](docs/FRONTEND_MODULE_REACT_HOST.md)
- [升级所有权预检](docs/APP_UPGRADE_PREFLIGHT.md)

## 日常运维、安全与恢复

系统日志、宿主回执、任务看板、发布记录分别展示实际证据。回执过期或不可用不视为健康。HostOps 心跳可选传输有限的合并历史；先升级网关，再安装 reviewed Agent 并启用。跨 OS 用户访问不会自动授权。

更新失败时保留数据库与本机配置，核对日志、端口、运行 SHA 和回退证据。不要删除锁、清空 journal、复用旧测试或强推绕过保护。部署 .env 及 .base-preview.env 必须是运行用户拥有的普通文件，权限 600 或 400。不要将凭据提交至仓库。

参见 [HostOps 安装](deploy/hostops/README.md)、[反馈交付](docs/FEEDBACK-DELIVERY.md)、[回执交付](deploy/macci/RECEIPT-DELIVERY.md)。

## V0.6.0 集成候选

候选把 W00–W10 的隔离模块放在同一棵树上，并用 W02 作为唯一认证实现、W01 作为事件存储。生产开关保持关闭。只读控制面路由 `/api/v1/control/board` 在没有配置控制根时返回空列表和明确原因，不写入、不展示演示任务。

候选集成历史见 [PR #227](https://github.com/layho/web-app-init-base-env/pull/227) 与 [Issue #226](https://github.com/layho/web-app-init-base-env/issues/226)。CI 镜像构建时下载锁定 wheel，测试容器离线从本地 wheel 安装；Preview 交付需核对精确候选的可信状态、部署及回滚证据和公网运行 SHA。

W07 目前仅有隔离状态机证据，Preview 实机验收仍需宿主适配器及真实的切换、恢复与回滚记录。 在 Preview 宿主可从候选开发检出执行 `python3 -m deploy.hostops.preview_preflight <Preview运行目录>`，只读核对服务状态、HTTP 健康和运行 SHA。macOS 使用 `system/com.layho.basepreview.web`，Linux 探测为 Preview 单独配置的 `basepreview-web.service`。服务运行目录必须匹配。

迁移、回滚和验收清单见 [检查清单](docs/v060/12-w11-checklists.md)。74 项追踪见 [追踪表](docs/v060/11-w11-integration.md)。共享文件改动清单见 [共享文件](docs/v060/13-w11-shared-files.md)。

## 文档导航

- [App-init 操作指南](docs/APP_INIT_GUIDE.md)
- [App-init 技术规范](docs/APP_INIT_SPEC.md)
- [App-init 测试与验收标准](docs/APP_INIT_ACCEPTANCE.md)
- [App-init 异常诊断、恢复与卸载](docs/APP_INIT_TROUBLESHOOTING.md)
- [协作规范](docs/AGENT_COLLABORATION.md)
- [版本开发规范](docs/VERSION_DEVELOPMENT.md)
- [版本计划](docs/RELEASE_PLAN.md)
- [API 同步与性能诊断](docs/API_PERFORMANCE.md)
- [V0.6.0 契约](docs/v060/README.md)
- [集成队列](docs/v050-integration-queue.md)
- [后端模块 SDK](docs/BACKEND_MODULE_SDK.md)
- [前端模块 SDK](docs/FRONTEND_MODULE_SDK.md)
- [升级所有权预检](docs/APP_UPGRADE_PREFLIGHT.md)

## 依赖及回归

运行和测试依赖分别由 requirements-runtime.in 和 requirements-dev.in 声明，锁文件含发行包哈希。修改依赖后重新生成：

```bash
uv pip compile --universal --python-version 3.10 --generate-hashes requirements-runtime.in -o requirements-runtime.txt
uv pip compile --universal --python-version 3.10 --generate-hashes requirements-dev.in -c requirements-runtime.txt -o requirements.txt
```

开发测试使用隔离环境；完整候选以可信状态与精确四元组为准。历史版本详见 [版本记录](app/release_notes.json)，不以本文替代实际运行证据。
