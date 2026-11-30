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
- 故障注入必须使用另行审查的 Preview 专用注入点或隔离验收候选，确认只影响 Preview 健康或启动。当前候选无可直接调用的实机注入开关，不能通过修改 Main、数据库或生产网络制造失败。预先记录旧 SHA 和环境、前端资产及服务恢复方案。验证旧 SHA、检出和健康全部恢复，保存回滚结果。
- 受控中断后执行 `python3 -m deploy.hostops.preview_execute recover`。仅在 updater 已静止且证据一致时结算。残留锁、混合资产或未知健康状态必须保持冻结，由授权人员按现场证据恢复；不得直接删除锁或重新派发。恢复完成后撤销审批、恢复原有 Preview 自动调度，复核 Main 只读基线与新鲜的 MacCI 回执。

当前 Mac mini 的只读基线为 `db19bff19307fa763fd50e94b4cedfda7181a141`，专用 Web 和数据库作业在运行，健康探测通过。真实切换、故障注入、MacCI 成功及 Linux 实机证据待采集。
