# macOS 应用初始化

App-init 将空仓库初始化成独立运行、可登录、可反馈、可升级的 Web 应用。统一标准见
[操作指南](../../docs/APP_INIT_GUIDE.md)、[技术规范](../../docs/APP_INIT_SPEC.md)、
[测试与验收标准](../../docs/APP_INIT_ACCEPTANCE.md) 与
[异常诊断、恢复与卸载](../../docs/APP_INIT_TROUBLESHOOTING.md)。本目录内的文档只补充安装细节，
与统一标准冲突时以统一标准为准。

## 入口

独立入口 `bootstrap.sh` 保存为 `~/bin/app-init`：

```bash
bash ~/bin/app-init
```

入口检查网络与权限、拉取基座并启动安装。新应用推荐使用本机 Gitea：

```bash
bash ~/bin/app-init --gitea
```

它通过 Gitea API 自动创建仓库，推送 `main` 与 `preview`，分别安装数据库/Web/更新/反馈服务，复用 Tunnel 配置 Main 与 `pre-` Preview 域名，登记 Gitea 任务来源，并安装每应用 Agent 轮询器、project 桥和精确候选协调器；两套公网登录、运行 SHA 与反馈同步分别验证。生成应用含 exact-candidate CI，由已有应用协调器按精确回执推进分支并由对应 updater 部署。

执行器实例授权仍由应用所有者在基座页面确认；app-init 不代替授权，也不绕过 CI、质量门或协调器。
基座开发者可从本地副本运行内部入口：

```bash
APP_FORGE_PROVIDER=gitea APP_FORGE_BASE_URL=http://127.0.0.1:3000/api/v1 \
APP_FORGE_TOKEN=... bash deploy/app-init/app-init --gitea
```

内部入口默认使用 SSH；需要 HTTPS + 浏览器授权时追加 `--github-https`。

## 命令行

| 参数 | 作用 |
|---|---|
| `--install-deps` | 用 Homebrew 安装缺失依赖（node、postgresql@17） |
| `--seed-only` | 仅生成并推送应用基座，不安装服务 |
| `--gitea` | 使用本机 Gitea 一键初始化新应用（自动创建仓库） |
| `--github-https` | 通过 GitHub 浏览器登录初始化仓库（历史路径） |
| `--host-preflight` | 只读检查宿主平台、依赖及可用磁盘（退出码 0 通过、2 缺项） |
| `--plan --repo O/R --domain 域名 [--title 名称]` | 只读生成初始化计划与冲突检测，不写入 |
| `--control-adapter status\|plan\|record` | 只运行隔离生命周期适配器 |

计划模式示例：

```bash
bash deploy/app-init/app-init --plan --repo owner/repo --domain hunter.layho.com
```

## 交互输入

用户只输入必要信息：仓库 `owner/repo`、正式域名、管理员用户名与管理员密码。Gitea Token 自动复用宿主 `~/.config/v080-gitea/token`（或 `.config/gitea/token`、`.config/app-init/gitea-token`），仅缺失时才提示输入。
其余信息自动派生或发现：安装目录、端口、数据库、launchd 服务名、Cloudflare DNS/Tunnel 规则。

## 凭据与目录

- Cloudflare 配置保存为 `~/.config/app-init/cloudflare.json`（0600），字段：`account_id`、`zone_id`、
  `tunnel_id`、`api_token`；已有配置自动复用。
- 应用目录：`~/Projects/app-init/owner--repo`；旧 `~/Applications/app-init/owner--repo` 沿用，不自动迁移，
  两处同时存在时中止核查。
- 应用 `.env` 与应用 `.git/app-init-credentials`（HTTPS 模式）均为 0600。
- 初始化完成后自动签发 Agent Service 应用凭据并写入 `.git/agent-service-token`，同时写回 `BASE_AGENT_*` 配置。
- 应用自动化运行时以 `_basepreview` 安装来源轮询器与 project 桥，协调器以当前用户安装；工作区在 `/private/var/db/base-agent-workspaces/<project>`，凭据在 `/Users/_basepreview/.config/basepreview/apps/`。
- 新应用 CI 使用宿主全局 `v080-ci-container`/`v080-ci-offline` runner 与 `/ci-exchange` 卷；不要求每仓库注册 runner。

## 完成条件

安装只有在服务实际启动、运行 SHA 一致、公网 HTTPS 登录/会话恢复、反馈同步产生 Issue 编号后才算完成；
仅“launchd 服务已注册”不算启动成功。

## 双环境与端口预留

双环境配置和部署现在由主交互流程调用：

- `dual_environment.py`：Preview 域名派生、环境规划与初始化 metadata。
- Main 与 Preview 使用独立 Git checkout、`.postgres`、socket、`.env`、launchd label 及 updater 分支；复用现有部署路径。
- 新应用的 Main/Preview 端口通过现有 `port_reservation` 模块在 `~/Projects/app-init/.host-resources/` 原子保留。
- Main `logs/app-init-progress.json` 为权限 0600 的阶段恢复信息；失败时保留已创建资源。

## 宿主机预检

在候选仓库内运行 `bash deploy/app-init/app-init --host-preflight`。该命令从当前宿主读取发行版、架构、
依赖命令可见性与可用磁盘，按平台表判定，输出 JSON。退出码 0 表示预检通过，2 表示缺项。预检只用于安装前
检查；服务启动、端口预约、凭据、部署回滚与 CI 需单独验证。
