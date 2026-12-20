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
| Preview `prepare` 报 `Wrong origin` | 核对 Preview `.env` 的 `APP_PUBLIC_ORIGIN` 与当前分支的 `manage.sh` 预期值；旧生成脚本把 Main 域名用于两个环境 | Preview 脚本需在 `TRACK_BRANCH=preview` 时校验 `https://pre-<Main域名>`，并使用已登记的 `APP_INIT_PORT`；先通过本地 Web 健康与端口检查，再查 Tunnel/DNS/TLS；不要重建 Main |
| Preview 登录/健康失败 | Preview 日志、`.env`、`TRACK_BRANCH=preview` | 先验证 Preview 数据库 socket、Web listener 与本机 `/api/health`，再检查 Preview DNS/Tunnel/TLS；不要切换 Main 数据库 |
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

先运行只读计划，按资源登记核对待停止、注销、删除、保留和未知项：

```bash
bash deploy/app-init/app-init --gitea --uninstall --repo OWNER/REPO
```

执行时必须将计划 SHA256 和精确仓库身份一并确认；普通卸载保留源码、数据库与应用凭据。彻底卸载还需显式输入 `DELETE OWNER/REPO`，删除范围限于清单登记的本机应用文件，不删除远程仓库。所有服务和共享目录都逐项验证所有权，管理员操作通过交互式 sudo。失败会保留卸载 journal，重复执行从未完成的资源继续。

执行卸载时会先核对待处理的服务、端口、仓库标签、路径及 Cloudflare 资源，再隔离任务和停止服务。Cloudflare 账户、区和 Tunnel 与应用级登记核对，DNS 和回源规则分别按对应字段及远端记录核对。基座升级沿用该登记。预检失败时修正报告的配置来源或身份，然后重新生成计划。若更新后重试旧失败事务，沿用原 journal，已注销和已移除的资源会跳过。

没有资源清单的旧版/部分安装不会自动按名称猜测资源；先用其 `.app-init.json` 做只读盘点，并将清单化迁移纳入初始化恢复。若公共升级调度器仍登记该仓库而安装版本未提供 `unregister`，或记录的 scheduler 运行时缺失、为符号链接、所有者/权限不安全，卸载会在停服前中止并保留 journal。恢复经现有发布机制安装的安全 scheduler runtime 后，重新生成并核对 dry-run 计划再继续；不要手动编辑共享 registry 或授权文件。Agent Service 返回 HTTP 409 表示应用仍受保护或有在途任务，卸载不会继续处理后续资源；待任务完成或保护解除后，重新生成 dry-run，重新核对计划 SHA，再继续同一应用身份的卸载。主机 Cloudflare 凭据、公共 Agent Service、HostOps、Gitea、MacCI、Tunnel 守护进程及其他应用永远不由单个应用卸载。

彻底卸载时，受限的应用 Agent 工作区、日志和凭据由管理员授权后的清理进程核对逐级目录、资源所有者及文件类型。应用专属 Git 凭据脚本也列入清单。若核对不通过，修正现场后重新生成计划并沿用卸载 journal。

卸载失败后若 journal 为 `uninstalling`/`uninstall_failed`，且公共注册未变为 `removed`，可以运行 `--restore-lifecycle --repo OWNER/REPO --confirm-repository OWNER/REPO` 通过公共接口恢复已隔离的自动化。接口不可用、身份不符或注册已注销时保留现场；不要手改 manifest 或共享登记。恢复重试沿用同一 restore UUID；确认成功后新卸载轮次会使用全新 UUID。
