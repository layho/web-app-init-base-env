# App-init 异常诊断、恢复与卸载

## 1. 日志与证据位置

- Main 日志：`~/Projects/app-init/owner--repo/logs/`；Preview 日志：同级 `owner--repo-preview/logs/`（旧 Main 目录继续沿用）。
- 数据库错误：`logs/<label>.db.err`。
- 应用元数据：Main checkout `.app-init.json`。
- 阶段检查点：Main `logs/app-init-progress.json`；保留此文件后可重跑 app-init 对账恢复。
- 端口保留：`~/Projects/app-init/.host-resources/port-reservations/`；仅用 `port_reservation.release` 回收由目标应用所有的保留。
- Cloudflare 配置：`~/.config/app-init/cloudflare.json`（0600）。
- 应用环境：应用目录 `.env`（0600，勿提交到仓库）。

## 2. 常见故障与恢复

| 现象 | 排查 | 恢复 |
|---|---|---|
| 入口网络检查失败 | 检查代理地址与宿主网络诊断服务 | 输入可用 HTTP 代理并复测；保持系统代理与生产网络设置不变 |
| 提示缺少依赖 | `check_dependencies` 缺 node/npm 或 PostgreSQL | `bash deploy/app-init/app-init --install-deps` 经 Homebrew 补齐 |
| 数据库启动超时 | 查看 `logs/<label>.db.err` | 核对 `initdb`、socket 目录权限、磁盘空间；不删除锁与 journal |
| 端口冲突 | `--plan` 或安装时端口探测 | 换用空闲端口或先停止占用进程；禁止覆盖其他应用端口 |
| Preview 登录/健康失败 | Preview 日志、`.env`、`TRACK_BRANCH=preview` | 检查 Preview 数据目录、服务与 `pre-` Tunnel 路由；不要切换 Main 数据库 |
| 重跑资源不一致 | `app-init-progress.json` 与两环境 metadata | 核对 Gitea refs 与实际端口；不要删除目录或覆盖 `.env` |
| Cloudflare 冲突 | `map_domain` 报 DNS/回源冲突 | 先核对现有记录与 Tunnel ingress，不修改其他应用映射 |
| 公网 SHA 不一致 | `verify_public` 输出期望/实际 | 核对部署 SHA 与服务实际运行版本，定位未重启或回退 |
| 登录失败 | 会话/Cookie/CSRF 校验失败 | 核对 `APP_PUBLIC_ORIGIN`、`APP_COOKIE_SECURE` 与 Tunnel 回源 |
| 反馈不同步 | Issues 写权限不足 | 核对仓库 Token 权限（Issues 读写）；SSH 模式核对账号权限 |
| 目录冲突 | 新旧两处应用目录同时存在 | 人工核查后二选一，不自动迁移 |
| Gitea 权限校验失败 | `APP_FORGE_TOKEN` 缺写权限 | 核对 Gitea REST `permissions.push` 与最小权限范围 |

## 3. 恢复原则

- 更新失败时保留数据库与本机配置，核对日志、端口、运行 SHA 与回退证据。
- 不要删除锁、清空 journal、复用旧测试或强推绕过保护。
- 凭据永不写入日志、Issue、PR 或测试报告；发现泄漏立即轮换并回收授权。

## 4. 卸载

卸载需在当前用户与宿主授权下进行，按依赖顺序停止并回收：

1. 停止 launchd 服务：

```bash
sudo launchctl bootout system/<label>.web
sudo launchctl bootout system/<label>.updater
sudo launchctl bootout system/<label>.feedback
sudo launchctl bootout system/<label>.db
sudo rm -f /Library/LaunchDaemons/<label>.plist /Library/LaunchDaemons/<label>.db.plist
```

2. 释放端口预留：调用 `port_reservation.release(root, port, label)` 或删除对应预留文件（仅限本应用）。
3. 移除 Cloudflare DNS 与 Tunnel 回源规则（只删本应用条目，不修改其他应用映射）。
4. 删除应用目录（保留前先备份数据库与应用 `.env`，确认不再需要）。
5. 删除 `~/.config/app-init/cloudflare.json` 仅当本机不再初始化任何应用。

卸载不得影响其他应用的目录、端口、数据库、服务与域名映射。
