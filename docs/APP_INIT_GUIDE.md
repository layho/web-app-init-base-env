# App-init 用户操作指南

App-init 把一个空仓库初始化成独立运行、可登录、可反馈、可升级的 Web 应用：生成应用代码、独立数据库、独立端口、独立 launchd 服务、Cloudflare 域名与 HTTPS 入口，并接入本机已安装的基座升级调度器和公共 Agent Service（如已授权）。

本文描述当前 Gitea/Apple Silicon 路径。初始化会协调仓库、隔离的 Preview/Main 运行环境及已有宿主服务；只有真实回执和运行 SHA 才能证明交付。

## 支持范围

- 仅支持 macOS 原生宿主（Apple Silicon 与 Intel，标准 Homebrew 路径）；Linux 宿主延期，未交付。
- 使用有管理权限的普通 macOS 用户运行，不要用 root 直接运行完整初始化。
- **Gitea 双环境初始化已接入**：创建空仓库并推送 `main` 与 `preview`，两套工作区、PostgreSQL 数据目录、端口、服务及 `domain`/`pre-domain` Tunnel 路由分别验证。
- 初始化完成后自动签发应用凭据并登记公共 Agent Service（可用时），基座页面可直接授权实例。
- 复用宿主 Gitea、Actions Runner、Agent Service、Tunnel 与通知基础设施；不重复安装或重启正常共享服务。应用实例仍须所有者按现有授权启用执行器；无 AI 配置时应用仍可登录和手动使用。
- GitHub 路径保留用于历史迁移，不再是当前基座的主路径。

## 首次使用准备

| 项目 | 内容 | 说明 |
|---|---|---|
| 空仓库 | `owner/repo`，启用 Issues | 创建时跳过 README、许可证和 .gitignore |
| 仓库写权限 | 宿主已配置的 Gitea Token | 自动复用 `~/.config/v080-gitea/token`（或 `.config/gitea/token`、`.config/app-init/gitea-token`）；仅缺失时才提示输入 |
| 域名 | 正式域名，如 `hunter.layho.com` | Preview 域名自动为 `pre-hunter.layho.com` |
| 管理员 | 用户名 + 密码 | 密码 12–256 个字符，隐藏输入 |
| Cloudflare | Account ID、Zone ID、Tunnel ID、API Token | 仅首台 Mac 配置一次，保存为 `~/.config/app-init/cloudflare.json`（0600） |
| 依赖 | Git、Python 3.10+、Node.js/npm、PostgreSQL | 可用 `--install-deps` 经 Homebrew 补齐 |

## 快速开始

把独立入口保存为 `~/bin/app-init` 后运行：

```bash
# 本机 Gitea 新应用（推荐）
bash ~/bin/app-init --gitea

# 历史 GitHub 路径
bash ~/bin/app-init
```

`--gitea` 入口检查本机 Gitea 可达后，提示输入有仓库写权限的 Gitea Token，拉取基座并启动初始化；新仓库由初始化器自动创建，不需要预先手工建仓库。

基座开发者也可以从本地副本运行内部入口：

```bash
APP_FORGE_PROVIDER=gitea APP_FORGE_BASE_URL=http://127.0.0.1:3000/api/v1 \
APP_FORGE_TOKEN=... bash deploy/app-init/app-init --gitea
```

## 初始化交互与自动生成

初始化只向用户询问必要信息：

1. 仓库 `owner/repo`。
2. 正式域名。
3. 管理员用户名。
4. 管理员密码（隐藏输入）。
5. Gitea Token：**默认不询问**，自动复用宿主已配置的私有 Token；只有宿主未配置时才提示隐藏输入。

其余信息全部自动派生或发现，不重复询问：

- 应用显示名称（默认取仓库名）。
- Preview 域名：`pre-<正式域名>`。
- 应用安装目录：`~/Projects/app-init/owner--repo`（旧 `~/Applications/app-init/owner--repo` 继续沿用，不自动迁移；两处同时存在时中止核查）。
- 独立端口对：由应用标识确定 Main 候选，Preview 默认加 1000；两端口都空闲才采用。
- Main、Preview 使用不同 checkout、PostgreSQL cluster/socket、`.env`、服务及日志。
- Main 服务名为 `<label>.*`，Preview 为 `<label>.preview.*`；updater 分别跟踪 `main` 与 `preview`。
- `logs/app-init-progress.json` 记录阶段和 SHA，不含凭据；失败重跑先对账已有资源。
- 新应用端口使用现有 `port_reservation` 原子保留在 `~/Projects/app-init/.host-resources/`，与应用 metadata 一并供计划模式检查。
- Cloudflare DNS 与 Tunnel 回源规则。

## 只读计划与冲突检测（plan/check）

在写入任何内容之前，可以先只读生成完整初始化计划并做冲突检测：

```bash
bash deploy/app-init/app-init --plan --repo OWNER/REPO --domain hunter.layho.com [--title 应用名]
```

输出 JSON，包含派生配置（目录、端口、域名、数据库、服务名）和可观测冲突（目录归属、端口占用等）。存在阻塞性冲突时退出码为 1，无阻塞冲突时为 0。计划模式不写入、不安装、不修改任何资源。

从 Gitea 下载的入口可先执行 `bash ~/bin/app-init --gitea` 自动检查本机 Gitea API、精确 Runner 标签、Agent Service、Cloudflare 凭据及运行依赖；该检查不安装或重启共享服务。

## 完成条件

初始化只有在下述全部真实验证通过后才算完成：

- Main 与 Preview 本机服务分别启动，运行 SHA 与部署版本一致。
- 两个公网 HTTPS 域名的登录、会话恢复、运行 SHA 核对通过。
- 反馈同步到 Issues 并产生编号。
- 基座升级调度器与应用专属 Agent runtime 接入；执行器授权沿用所有者现有确认流程。

仅“launchd 服务已注册”不等于应用启动成功。详细验收标准见 [测试与验收标准](APP_INIT_ACCEPTANCE.md)。

## 升级与日常运行

- 新应用跟踪自己的 `main` 分支；`.updater` 每 5 分钟检查一次更新，网页手动更新使用同一交付机制。
- 检查更新是只读动作，不等于部署。
- 自动升级调度器只创建草稿 PR，不会跳过测试或直接覆盖业务代码。

## 应用卸载

先只读查看完整资源计划；它按 app-init 持久化登记列出 Main/Preview 服务、端口、域名映射、Agent 注册、调度登记、源码、数据库和凭据：

```bash
bash deploy/app-init/app-init --gitea --uninstall --repo OWNER/REPO
```

普通卸载保留本机源码、数据库、应用凭据及远程仓库。查看计划末尾的 `plan_sha256`，核对停止、注销、删除和保留清单后，才可精确确认执行：

```bash
bash deploy/app-init/app-init --gitea --uninstall --repo OWNER/REPO \
  --apply-uninstall --confirm-repository OWNER/REPO --confirm-plan <计划SHA256>
```

彻底卸载另行删除本机源码、数据库及应用配置/凭据，仍保留远程仓库；必须同时输入 `--purge-data --confirm-purge "DELETE OWNER/REPO"` 和当前计划 SHA。服务操作使用交互式 sudo，不保存管理员密码。任何身份、配置或状态与清单不符都会停止并留下可恢复 journal。不要直接 `rm` LaunchDaemon、端口预留或 Cloudflare Tunnel 配置。

如果应用仍登记在基座升级调度器，或持有持久化自动合并授权，而当前共享运行时没有安全注销/撤权命令，卸载会在任何资源变更前中止。不要手工删除调度登记文件或授权文件；需要先通过基座维护流程提供可审计的撤销操作，再重试同一卸载计划。

如果卸载在公共自动化已隔离、但任何公共注册尚未注销时失败，可显式恢复原注册：

```bash
bash deploy/app-init/app-init --gitea --restore-lifecycle --repo OWNER/REPO \
  --confirm-repository OWNER/REPO
```

该操作只适用于 `uninstalling`/`uninstall_failed` journal，要求公共 Agent Service 和调度器接口可用，并精确确认仓库身份。它先恢复 Agent 需求摄取与领取，再恢复调度及其自动合并授权。任一接口未确认时保留失败状态，使用相同命令安全重试。阶段 UUID 保存在本地 journal 中；restore 确认后，下一次卸载会创建新的阶段 UUID 轮次，旧轮次保留作审计。若任一公共注册已注销，禁止 restore；需重新初始化并取得新注册代次。

## 相关文档

- [技术规范](APP_INIT_SPEC.md)
- [测试与验收标准](APP_INIT_ACCEPTANCE.md)
- [异常诊断、恢复与卸载](APP_INIT_TROUBLESHOOTING.md)
