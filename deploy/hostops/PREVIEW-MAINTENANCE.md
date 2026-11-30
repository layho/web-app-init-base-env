# V0.6.0 Preview 维护窗口

适用范围为基座 Preview。PR #227 的 456f59c 候选及其正式测试证据单独保留。新观察器候选需要新一轮独立源码审查，首次 root 安装需要明确授权。恢复原型单独评估，维护窗口不部署它。Main 发布协调器维持原有暂停状态。

## 窗口前

1. 通过任务看板、MacCI 回执和 GitHub 核对发布候选的 HEAD、base、测试 merge、Owner 授权和预期 Preview ref。候选变化时重新走对应评审及测试门禁。Linux 用现有 Lima VM，核查本地 HEAD 到官方 Preview ref 的快进关系。
2. 用系统内 HostOps 的 `host.health`、`service.inventory`、`agent.snapshot` 和系统日志采集基线。记录实际 Preview UID、注册服务、端口、运行 SHA、数据库角色和证据路径。未知的证据由宿主预检补齐。
3. 核对 Preview 私有数据目录、数据库身份及备份目标。将 Preview 数据和配置备份到仅维护人员可读的独立路径，在隔离位置演练恢复。记录 plist、systemd 配置、有效 ACL 和各 Preview 调度任务的原始启用状态。
4. 取得精确观察器源码、plist、unit 和 drop-in 的独立批准，保存逐文件摘要。核对系统解释器、配置、启动项、日志目标及每层祖先的所有权、mode 和实际 ACL。macOS 使用 `/private/etc/basepreview/observer/preview-observer.py`，不调整 Homebrew 目录权限。Linux 检查合成后的 Web unit 包括 `ExecStartPre=+` 的环境来源、工作目录、权限和沙箱例外。实际生效的 `UnsetEnvironment` 需包含随候选交付的加载器变量清单，且无后置 drop-in 重置。所有环境配置文件都须由管理员控制。macOS 以 `/usr/bin/python3 -I` 只读确认实际解析到的解释器和 Framework 路径，再检查整条路径的 owner、mode、ACL 及代码签名。

## 同一维护窗口内

1. 暂停并排空已批准变更的 Preview 入口和消费者，确认未处理部署事务及进程状态。保留原始服务注册和启用状态。
2. 配置 Preview 专用 UID、目录、数据库权限、仓库只读 Deploy Key、受保护的本机标识与精确部署审批。用实际账户验证可以使用 Preview，且不能修改 MacCI 或观察器材料，不能读取生产凭据或控制实际存在的生产服务。用受控探针检查 macOS ACL 的继承、读写权限，检查 Web 指定 Draft 测试到 MacCI 回执的跨 UID 链路。
3. 安装已批准的观察器配置。启动后从真实服务记录比对启动见证、UID、PID、启动身份、实际 checkout 和回环监听。检查观察器无证据、暂停和过期时的拒绝行为，以及系统内快照显示的时间。执行命令及回滚按 [观察器安装契约](PREVIEW-OBSERVER.md)，实际摘要与独立批准逐项匹配。
4. 只恢复经批准的 Preview 调度。通过既有 updater 按快进门禁部署精确候选，核验应用健康和精确运行 SHA。使用站内诊断及已授权的 Preview 故障注入验证自动回滚，记录失败 SHA、恢复 SHA、held SHA、运行健康、事务号及观察器采样时间。再验证重复请求和中断后只对账一次。Linux 和 macOS 各自独立记录。
5. 若隔离、证据或服务切换不符合预检，停止 Preview 切换，按记录撤销本次 Preview 审批，恢复原启动注册、权限及 Preview 服务。确认恢复前的健康、运行 SHA、证据通道及启用状态后关闭窗口。

正式验收需要保存授权、安装摘要、各平台实际服务状态及测试回执。隔离 Git、测试夹具以及只读诊断只作为各自层级的证据。

## 恢复集成候选附加验收

新恢复通道独立于 PR #227。首次批准前，依照 [观察器安装契约](PREVIEW-OBSERVER.md) 和 [管理员操作手册](../../docs/v060/handoff/MACOS-ADMIN-OPERATIONS.md) 审核权限和服务。普通切换及回滚先验收，自动恢复单独记录证据。

- **只读预检。** Linux 用 `systemctl show basepreview-web.service -p FragmentPath -p DropInPaths -p User -p Group -p WorkingDirectory -p EnvironmentFiles -p UnsetEnvironment` 检查实际合成 unit。核对系统解释器、配置和启动材料所有祖先的 owner、mode、ACL。macOS 用 `launchctl print system/com.layho.basepreview.web` 核实注册和 PID，通过 `codesign --verify --strict` 核验实际解释器和启动材料。管理员认证后运行已有 ACL 探针，以两个实际 UID 验证访问范围。归档时去除环境值和凭据。
- **备份和撤销。** 依照管理员操作手册备份 Preview-only 数据库、service 定义、配置和 ACL，隔离恢复演练通过后才切换。故障注入使用绑定精确 SHA 的 Preview 审批，结束时撤销。恢复时按原注册和权限顺序，核对原运行 SHA、健康和调度任务状态。
- **普通切换证据。** 分平台记录精确三元组、官方 Preview ref、实际 checkout、PID/UID/启动身份、监听、健康、事务、held SHA 和恢复 SHA。Linux 当前 VM 检出 `0bfd87d01be6bf43d7cb1489482512db99a34544` 是已测试 merge `895199cbb5ee9ca040063e24cf82ebaf9f2b74d6` 的祖先。待官方 Preview 到达该授权候选后按现有门禁快进。
- **自动替换预检。** 已审查的 root 启动器必须实际从只读代际启动 Web，并独立记录 Git SHA、完整镜像摘要、PID/启动身份和解释器。让观察器、全部服务切换入口和代理使用同一受保护锁，收回可绕过它的旧定时任务和直接服务写权限。验证 Linux Unix socket 实际 UID 权限。macOS 仍需独立验证对端内核凭据和 ACL。新 IPC 模块须经过可信 MacCI 代际安装审查。
- **中断验收。** 结果未知时同时阻止后续远端写入和本机部署。跨进程的 root 持久待决记录和精确对账是自动恢复的启用前置条件。验证网络中断、进程退出及重复请求，只有精确成功或可证明未发送、拒绝才恢复调度。root 监听服务和实际服务重注册放在批准后的同一次维护窗口。

自动恢复保留精确 Owner 授权、正式 MacCI 和 Preview 非强制推送门禁。

### 持久屏障迁移顺序

1. 先排空调度和 Git 进程。在既有 MacCI 保护目录核对普通与托管两套台账，记录精确回执。只要存在无法对账的尝试、两库冲突或仅存在 UNKNOWN 预约，就保持原运行时和部署入口冻结。
2. 复审并校验新 installer 和四个固定 blob 后，使用既有受控运行时代际切换。禁止用旧版 installer 直接操作四模块代际。新安装器在任一模式待决时阻止运行时回滚。详见 [运行时契约](../macci/UPGRADE.md)。
3. Linux 由管理员一次性建立受保护根目录、专用组锁和归 MacCI UID 的待决记录目录。实际 Preview UID 需能检查标记但不能修改或移除。正式服务切换前验证所有活动写入入口，包括计划任务和直接重启权限。macOS 本轮仅验证了流式 Unix socket 的内核对端身份，实际跨 UID ACL、完整协议及启动器仍需复审与现场核验。
4. 用隔离的完整只读应用制品验证启动见证、解释器、依赖、导入路径、UID、健康和回滚。随后验证网络断开及实际重启后的精确对账。旧 SHA 遇到未决不能解除屏障。只有与同一事务对应的明确拒绝、未发送证据或远端精确成功才可清理。
