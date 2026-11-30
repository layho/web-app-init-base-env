# W07 Preview 实机验收

## 准入与顺序

1. 保留 PR #227 的 Runner 审查锚点 `e514053e37a3555a73e72139ccfec6333323aa16` 和安装器摘要 `242097ea3f697ca5609fd2988a64a635640df1f368b391e9b683ac6ea42d889a`。只有独立审查通过且 Owner 批准维护窗口后，才重新固定安装器并升级。按 [首次迁移维护窗口](../../deploy/macci/UPGRADE.md#first-dispatcher-migration-window) 备份、暂停、验证和恢复。四个 MacCI 任务标签为 `com.layho.macci`、`com.layho.macci-preview-merge`、`com.layho.macci-main-publish` 和 `com.layho.macci-receipt-delivery`。暂停的是维护任务，Main web、所有数据库及网络不在窗口内。
2. 在原候选上完成正式 MacCI 复测。记录原始状态创建者、head、base、merge 和回执时间。保留旧候选的结果；W07 新候选形成后重新取得精确回执。可以在独立分支审查 W07 差异，再将已核对的提交快进到 #227，保留原审查锚点和摘要。每次 Preview 基线变化都要重新核对合并对象与回执。
3. 新候选获批准后，通过既有 Preview 协调器和 updater 部署含精确更新入口的引导候选。引导部署使用已安装的常规 updater，不依赖刚加入的 W07 执行入口。核实健康、运行 SHA、检出 SHA 和脚本入口。然后对后续真正发生版本切换的正式候选重复 MacCI 和 Preview 授权。对相同 SHA 的健康检查只计为无变更或幂等结果。
4. 经 Owner 审查后，在受信安装位置运行本地 W07 入口。仅指定的非 root Preview 服务账户可操作。该账户本身是宿主信任边界，不能把其 shell 或服务控制权限发给普通用户。独立验证该账户无法控制 Main 服务。Linux 必须另行确认专用 systemd 单元、受限重启权限、服务工作目录及数据库 socket；缺少 Linux 实机时记录未验证。

## 预检、审批和执行

- 查询 Mac mini 的 `system/com.layho.basepreview.web`、`system/com.layho.basepreview.db` 和 `system/com.layho.basepreview.updater`。核对专用工作目录、Web 监听和 Preview PostgreSQL 私有 socket。使用 `python3 -m deploy.hostops.preview_preflight "$HOME/web-app-init-base-env-preview"` 记录基线。留存 Main 的只读基线供对照。
- 在 W07 受控实机窗口暂停 Preview 自动 updater，避免自动任务争抢工作目录。保持 Preview Web 和 PostgreSQL 运行。记录原调度状态，等待当前 updater 退出。实际运行前确认精确目标仍是已批准的远端 Preview commit。
- 管理员使用 `sudo install -d -o root -g wheel -m 0755 /etc/basepreview` 创建 macOS 审批目录。审查完整 JSON 后，使用 `sudo install -o root -g wheel -m 0444 <已核对的审批文件> /etc/basepreview/deployment.json` 安装。Linux 管理组按本机约定选择。审批 JSON 按 [本地部署入口](../../deploy/hostops/README.md#local-preview-deployment) 填写，绑定非 root UID、固定仓库、Preview、有效期和完整候选对象。管理员撤销时移除审批文件；可保留一份已过期的 root 文件供指定账户只读诊断和对账。
- 指定账户执行 `python3 -m deploy.hostops.preview_execute status`，确认没有未决事务后执行 `python3 -m deploy.hostops.preview_execute deploy`。记录执行结果、操作记录、检出 SHA、运行 SHA、健康、服务标签和实际 MacCI 回执。部署完成后复用原审批应被拒绝。重复同一已授权操作的审计必须显示没有二次派发。
- 故障注入使用另一份精确候选审批，在 JSON 顶层加入 `"fault": "reject_healthy_switch"`。该开关仅对指定非管理员 UID、指定 Preview SHA 和有效期生效。执行同一 `preview_execute deploy` 命令。独立更新器先完成真实重启并通过候选健康检查，再人为拒绝此次提交，记录 `preview_fault_injected` 并执行已有回滚。以紧邻的 `rollback_ok`、旧检出 SHA、旧运行 SHA、健康及恢复资产记录作为验收证据。该故障不执行数据库迁移，也不改网络或 Main。预演回滚后该候选会被持有，应由 Owner 按下一精确候选处置，不清理失败标记来重复注入。
- 受控中断后执行 `python3 -m deploy.hostops.preview_execute recover`。仅在 updater 已静止且证据一致时结算。残留锁、混合资产或未知健康状态必须保持冻结，由授权人员按现场证据恢复；不得直接删除锁或重新派发。恢复完成后撤销审批、恢复原有 Preview 自动调度，复核 Main 只读基线与新鲜的 MacCI 回执。

当前 Mac mini 的只读基线为 `db19bff19307fa763fd50e94b4cedfda7181a141`，专用 Web 和数据库作业在运行，健康探测通过。真实切换、故障注入、MacCI 成功及 Linux 实机证据待采集。


## 集中授权清单

| 操作 | 前置条件与执行 | 影响和回退 |
| --- | --- | --- |
| 固定安装器及 Runner 首次迁移 | 独立审查逐项确认 `e514053` 及四份 pin；记录 `launchctl print gui/<uid>/<label>`，确认四任务无执行中工作。按原启用状态用 `launchctl bootout gui/<uid>/<label>` 暂停对应任务。依 [维护手册](../../deploy/macci/UPGRADE.md#first-dispatcher-migration-window) 备份并通过 `sudo install` 更新固定文件和独立 pin，然后用固定入口的 `--check`、`--apply`。 | MacCI 工作、回执投递及合并/发布调度短暂停止，Web、DB、网络不变。恢复原模块、固定安装器及 pin，或用 `--rollback <exact-active-generation>` 切回已核对的前代。只对之前启用的任务执行 `launchctl bootstrap gui/<uid> <原 plist>`。提前核对在该窗口恢复队列不会启动 Main 发布。 |
| 正式 MacCI 回执 | 恢复测试任务后，由既有 worker 定向执行 `runner.py --repo layho/web-app-init-base-env --pr 227 --force`。先测 Runner 审查候选；W07 复核和快进后再按新三元组重测。 | 只启用原隔离测试流程；不把本地回归或旧回执提升为新候选成功。 |
| Preview 引导和实机窗口 | W07 新候选通过正式 MacCI 后，由 Owner 发出既有 Preview 审批，等待 Preview 协调器及常规 updater 部署精确对象。记录基线后，待 updater 空闲并经批准用 `sudo launchctl bootout system/com.layho.basepreview.updater` 暂停自动 updater。 | 仅 Preview Web 在部署阶段重启。保留现有 Preview 更新器回滚流程。窗口结束用 `sudo launchctl bootstrap system /Library/LaunchDaemons/com.layho.basepreview.updater.plist` 恢复原调度。 |
| 执行账户与审批 | 管理员确认专用账户与 Preview 服务运行 UID 一致，并核对组、sudoers、服务管理 ACL 和 Main 运行账号；用 `id <preview-user>`、`sudo -l -U <preview-user>` 及 Main/Preview 服务和目录所有权的只读检查确认隔离。批准后按上文 `sudo install` 配置审批。当前 Mac mini 登录账号属于 admin 且拥有 Preview 进程，不能直接用作已证明隔离的执行账户。 | 账户变更若需迁移服务所有权，先单独复核仅影响 Preview 的范围；本方案不自动迁移。撤销审批文件及新增的 Preview 专用权限即可取消后续派发。 |
| 切换、故障与恢复 | 执行上文 `status`、`deploy` 和 `recover`；正常切换和注入使用分别批准的精确候选。核对旧/新 SHA、健康、事务状态和轮询证据，再恢复调度。 | 故障演练会导致 Preview Web 切换后立即回滚，需要有短暂中断窗口。发现资产、锁或进程状态不明确时保持冻结并由已授权运维处理。 |

## Linux 验收环境

当前 Mac mini 发现 Docker Desktop，未发现已安装的 UTM、Parallels、VMware、Tart、Lima 或 Multipass，以及可用的 Linux systemd 虚机。Docker Desktop 内部 VM 和普通容器不作为宿主验收环境。需要单独批准配置一台 Linux ARM64 systemd 虚机或指定现有 Linux 主机。使用独立磁盘、NAT/仅宿主网络、专用非管理员用户、固定 Preview 单元与数据库 socket；不接生产 Tunnel、数据库或凭据。验证后保存 systemd 单元状态、精确运行 SHA 和回滚记录。
