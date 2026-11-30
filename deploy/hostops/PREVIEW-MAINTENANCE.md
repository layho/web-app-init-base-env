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
