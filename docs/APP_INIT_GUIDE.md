# App-init 用户操作指南

App-init 把一个空仓库初始化成独立运行、可登录、可反馈、可升级的 Web 应用：生成应用代码、独立数据库、独立端口、独立 launchd 服务、Cloudflare 域名与 HTTPS 入口，并接入本机已安装的基座升级调度器和公共 Agent Service（如已授权）。

本文只描述已经能运行的能力；规划中的能力（Gitea 全量初始化、双环境自动开通等）在 [技术规范](APP_INIT_SPEC.md) 中显式标记为“待接线”，不得当作已交付。

## 支持范围

- 仅支持 macOS 原生宿主（Apple Silicon 与 Intel，标准 Homebrew 路径）；Linux 宿主延期，未交付。
- 使用有管理权限的普通 macOS 用户运行，不要用 root 直接运行完整初始化。
- **Gitea 单环境一键初始化已实现**：本机 Gitea 可自动创建空仓库、推送基座、安装本机服务、配置公网 HTTPS 并验证登录/反馈同步。
- 初始化完成后自动签发应用凭据并登记公共 Agent Service（可用时），基座页面可直接授权实例。
- 双环境（独立 Preview/Main）、Gitea Actions Runner 自动开通、通知服务自动接入仍待接线。
- GitHub 路径保留用于历史迁移，不再是当前基座的主路径。

## 首次使用准备

| 项目 | 内容 | 说明 |
|---|---|---|
| 空仓库 | `owner/repo`，启用 Issues | 创建时跳过 README、许可证和 .gitignore |
| 仓库写权限 | 宿主已配置的 Gitea Token | 自动复用 `~/.config/v080-gitea/token`（或 `.config/gitea/token`、`.config/app-init/gitea-token`）；仅缺失时才提示输入 |
| 域名 | 正式域名，如 `hunter.layho.com` | Preview 域名自动为 `pre-hunter.layho.com`（规划） |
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
- 独立端口：由应用标识确定候选范围，启动前探测空闲端口。
- 独立 PostgreSQL 数据目录与应用 `.env`（0600）。
- launchd 服务名：`<label>.db`、`<label>.web`、`<label>.updater`、`<label>.feedback`。
- Cloudflare DNS 与 Tunnel 回源规则。

## 只读计划与冲突检测（plan/check）

在写入任何内容之前，可以先只读生成完整初始化计划并做冲突检测：

```bash
bash deploy/app-init/app-init --plan --repo OWNER/REPO --domain hunter.layho.com [--title 应用名]
```

输出 JSON，包含派生配置（目录、端口、域名、数据库、服务名）和可观测冲突（目录归属、端口占用等）。存在阻塞性冲突时退出码为 1，无阻塞冲突时为 0。计划模式不写入、不安装、不修改任何资源。

## 完成条件

初始化只有在下述全部真实验证通过后才算完成：

- 本机 Web 服务实际启动，运行 SHA 与部署版本一致。
- 公网 HTTPS 登录、会话恢复、运行 SHA 核对通过。
- 反馈同步到 Issues 并产生编号。
- 基座升级调度器与公共 Agent Service（如已授权）完成接入。

仅“launchd 服务已注册”不等于应用启动成功。详细验收标准见 [测试与验收标准](APP_INIT_ACCEPTANCE.md)。

## 升级与日常运行

- 新应用跟踪自己的 `main` 分支；`.updater` 每 5 分钟检查一次更新，网页手动更新使用同一交付机制。
- 检查更新是只读动作，不等于部署。
- 自动升级调度器只创建草稿 PR，不会跳过测试或直接覆盖业务代码。

## 相关文档

- [技术规范](APP_INIT_SPEC.md)
- [测试与验收标准](APP_INIT_ACCEPTANCE.md)
- [异常诊断、恢复与卸载](APP_INIT_TROUBLESHOOTING.md)
