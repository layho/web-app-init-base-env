# HostOps 应用生命周期实施矩阵

关联 GitHub #515。开发基线为 Gitea Preview `de811d8a13e5a657f05668caa6ad43c82f133126`，对照 Main `861dac5ff3e9623bd42c0c035066cea362de27f8`。Mac mini 上 `com.layho.base-maintenance` 在 system 域运行，程序为系统 Python，入口及 LaunchDaemon 由 root 持有。诊断用 `com.layho.hostops.agent` 在非 root 登录会话运行。现有维护 socket 为 root 持有，模式 0666，旧协议在服务端校验 peer UID 和旧策略。当前普通 shell 的 `sudo -n true` 需要密码。

## R01～R29 核销与交付

| 工序 | 评审和要求 | 核销、模块与回归 | 实机验收 |
| --- | --- | --- | --- |
| W01 | R02、R13、R18～R24、R26～R29。调用链与保护范围 | 见下表。保留 HostOps 只读任务、签名、heartbeat、MCP、现有 Web 诊断和 Preview 精确候选授权。密码环境变量入口已移除。 | 已只读核实两类服务运行身份和 sudo 状态。 |
| W02 | R01、R03、R05、R06、R10～R12、R14、R25、R26、R29。信任主体、可信安装及双登记 | 已实现维护 daemon 的独立 schema 2 应用服务状态查询。peer UID 匹配独立 root 登记；请求 app/env/generation/resource 必须与登记匹配。无登记时拒绝。授权安装、控制器隔离与其余操作待接线。 | 待首次授权和独立身份实测。 |
| W03 | R04、R07、R14、R15、R17、R28。持久执行、审计、限额和恢复 | 旧维护 ledger 可持久拒绝重复 ID；应用查询已持久绑定请求摘要、调用者和授权范围，支持查询与未知结果。写操作状态机、排空和对账待实现。 | 待崩溃、重放、撤权、并发和审计失败验收。 |
| W04 | R02、R03、R06、R11、R18～R24。app-init 集成、受控目录和服务操作 | 拆分非特权准备与可信固定操作，使用 #513 业务清单、非 root 服务账户和独立权限登记。迁移剩余旧 sudo 调用。 | 待探针初始化、普通卸载重装、独立批准彻底清理和故障恢复。 |
| W05 | R07、R10、R17、R25、R27～R29。管理 UI 和 #516 公共接口 | 基座权限视图展示协议、范围、实际回执与授权状态。普通应用查询自身范围。授权管理经独立宿主可信入口。待接线。 | 待角色、应用隔离、Web 重启后回执查询验收。 |
| W06 | R08、R09、R13、R16、R17。迁移与实际交付 | 保留原测试与发布门禁，逐应用核对数据、服务归属和回退。 | 待 Lifecycle Probe 全流程、真实非特权身份与无 sudo 缓存验收。宿主重启须另获授权。 |

## 旧调用与迁移边界

| 调用 | 固定操作或替代路径 | 授权及后置条件 |
| --- | --- | --- |
| `app_init.install_job` 的 install、bootstrap、bootout | 可信服务模板和资源 ID，Web/DB/Updater/Feedback | 宿主登记绑定应用、环境、代次和非 root 用户。验证真实 launchd 域、标签、运行 UID、状态及本地健康。 |
| 应用 DB 准备和恢复 | 数据库初始化和迁移继续由应用账户运行；HostOps 注册该应用的 DB 服务 | 数据目录与资源登记一致，端口和 schema 通过现有探测。共享 PostgreSQL 及其他应用无授权。 |
| Agent 生命周期的 controller-token 读取 | 可信侧调用现有 Agent Service 的代次注册、排空和注销 | 公共凭据留在可信侧。只返回应用专属能力，核对代次、撤权和来源。 |
| 应用 Automation Installer | 非特权准备 + 已安装可信模板和固定运行时绑定 | 三个应用 launchd 任务由可信执行器注册，校验运行账户、路径和标签；可信侧不加载工作树安装脚本。 |
| 应用服务 kickstart、bootout、配置 unlink | 枚举 restart、stop、uninstall | 由登记派生标签，检查停止、注销及配置移除。未核验归属的既有资源不能自动接管。 |
| 凭据 chown 和专属目录、日志清理 | 精确资源 ID 的属主整理及清理 | 按登记核验文件类型、属主和目录链。彻底清理受独立授权约束，保留 Gitea 仓库。 |
| `manage.sh` GUI / system 服务管理 | 逐步切换到登记的域和固定服务操作 | 不接收任意 PID。完成后核对无 GUI 条件和运行 SHA。 |
| `preview_execute.py` 精确候选、Cloudflare 和 Gitea | 维持原非特权接口和各自独立授权 | HostOps 不授予部署接受权或 Tunnel、DNS 权限。 |
| 老 HostOps 服务维护、特权安装与恢复 | 保留现有系统级可信入口，独立于应用生命周期 | 首次授权、范围扩大和可信运行时升级需宿主授权。普通仓库、测试或 Web 会话无此权力。 |

### 有期限的委托续签

宿主所有者可在现有 `authorize-agent-delegations` 输入中为单个委托明确设置 `renew_until`。该时间是独立的授权截止时间，最长 30 天。可续签委托的每次有效期最长 24 小时，未声明 `renew_until` 的委托保持原签发时约定的期限。旧的已过期委托须由所有者重新明确授权，网页 Agent 授权不会改变宿主委托。

维护服务每分钟检查临近过期或已过期的可续签委托。在宿主策略锁下核对维护入口与选中的 Agent 制品、应用登记与授权范围后，原子更新委托到期时间。应用身份、环境、授权指纹、登记代次和操作不变。授权截止、应用授权撤销、登记代次已过或记录被移除时禁止续签。只有独立登记批准的直接后继代次可预续签，Agent 业务登记仍决定其何时可用。写入失败保留上次落盘状态并在维护日志记录失败，下一周期重试。

应用自动化工作区为项目桥保留对执行器新建 Git 文件的继承读取权限，并且仍按应用隔离。已有工作区不改写历史 ACL。项目桥读取已检查提交所需的 Git 证据失败时，保留原执行和提交并报告发布阻塞。

项目桥导入已核准的 Preview 引用时保留 Git pack，并关闭该次 fetch 的子模块递归。引用导入只更新当前仓库的对象和集成引用，无需读取由执行器管理的工作树索引。后续 Agent 集成和精确候选测试沿用原有流程。

## 已实现的本机操作契约

请求以版本 `schema=2`、`request_id`、`correlation_id`、`operation`、`app_id`、`environment`、`generation`、`resource_id`、`policy_revision` 提交。`service.status` 接受登记的 `web`、`db`、`updater`、`feedback`。ID 来源为 #513 应用登记的规范仓库名摘要；服务标签由服务端派生。拒绝多余、重复和不合类型的字段。失败返回稳定错误码。查询只返回有界状态、退出码和 PID，调用者身份由连接取得。

查询回执使用既有 SQLite 账本内的独立表。状态观察前记录请求和授权范围，以 `request.status` 查询原回执。同一请求 ID 改参拒绝；中断的观察返回 `UNKNOWN_OUTCOME`，明确需要新请求才能取得新观察。回执达到上限后拒绝新增，旧回执仍可查询。

应用 Web/DB 的 `service.start`、`service.stop`、`service.restart` 分别需要登记可信 plist 的 SHA-256。执行前验证 root 保护的 plist、固定标签、非 root 运行账户和已加载服务的账户。在策略锁内重查授权后执行固定 launchd 操作，启动核实运行 PID、停止核实卸载、重启核实同账户的新 PID。此回执不替代应用健康检查。

新服务使用由登记生成的固定 Web、DB、Updater、Feedback 模板。调用只携带资源 ID。模板的运行账户、Preview 端口来自宿主策略，工作目录由仓库身份及账户主目录确定，固定启动参数在非 root 服务进程内打开应用日志，保留已有日志诊断路径。既有定义只有内容一致才能幂等复用；未知定义需单独迁移。服务首次安装会在既有 root 账本绑定应用、环境、代次和定义摘要。旧代次即使定义字节相同，也不能由新代次接管或注销。注销在确认卸载并移除定义后释放绑定。常规重装先清理旧代次的服务再取得下一代授权。

首次安装或接管前，可运行 `app-init --hostops-service-plan main --repo OWNER/REPO --hostops-generation N --hostops-delegation-file FILE`。对 Preview 使用其独立委托及代次。四类服务逐一核对宿主模板、服务账户、策略登记端口、当前 launchd 定义和加载状态。已存在的未知定义、运行账户不符及注册端口冲突会拦截预检。该命令只读，执行安装时会重新核对资源。

可用 `--hostops-service-action install|uninstall` 管理获准的固定模板。安装前需核对准备好的应用资源，卸载需核对 Agent 业务代次及排空状态。已登记的 Web、DB 可以用 `--hostops-service-action start|stop|restart` 操作，参数包括仓库、环境、角色、代次、委托文件和稳定操作标识。后续用 `--hostops-service-action receipt` 配合原操作标识读取回执。权限与操作各自核对，回执只确认 launchd 结果，应用健康检查仍走原有探测。

已准备好源码、资源清单及应用访问凭据后，可用 `app-init --hostops-deploy-prepared PROFILE --repo OWNER/REPO --confirm-repository OWNER/REPO --gitea` 恢复现有部署阶段。私有 JSON 配置包含 `schema=1`、`repository`、`environments.main` 和 `environments.preview`。各环境只配置已批准的 `generation` 和不同的绝对 `delegation_file`。两套环境先核对资源计划，防止端口、运行账户或 Cloudflare 登记错配。DB、Web、Updater 和 Feedback 走固定 HostOps 模板并复用稳定请求标识。数据库和公网运行 SHA 的原有验证继续执行。仅提供部署委托时，此命令交付部署阶段。如果 Preview 配置包含 `registration_ids`，则继续使用已批准的 `register`、`credential`、`source` UUID 登记应用专属 Agent 凭据和 Gitea 需求来源，刷新 Preview Web，并通过受控模板安装运行时。自动化任务的凭据和工作区必须已准备并通过预检。

普通卸载使用 `--uninstall --repo OWNER/REPO --hostops-profile PROFILE` 生成 dry-run。使用同一配置加 `--apply-uninstall --confirm-repository OWNER/REPO --confirm-plan PLAN_SHA256` 执行。计划摘要包含 Main/Preview 代次。若 Agent 仍登记在 Preview，配置的 Preview 项增加 `removal_ids`，包含宿主已批准的 `quiesce`、`drain`、`unregister` 请求 UUID。执行前检查所有 launchd 目标和授权，再隔离、排空和注销 Agent 与公共调度。应用自动化的三个旧 LaunchDaemon 仅允许按独立批准的现有定义 SHA 在 Preview 注销。普通卸载保留源码、数据库、应用凭据和远程仓库。彻底卸载要求普通卸载及公共调度注销已经确认。执行 `--purge-data` 时使用带有 Preview `purge_ids` 的独立批准配置和 `--confirm-purge 'DELETE OWNER/REPO'`。受保护凭据、日志和工作区先按宿主登记的资源 ID、UID、设备及 inode 预检。已确认不存在的资源只接受缺失状态。固定清理程序以对应非 root 账户运行，拒绝跨挂载、符号链接跟随及未登记资源。保持只删除本地获准资源，远程仓库保留。

协调器遗留目录可以通过 `resource.cleanup` 清理。需要 Preview 撤权代次和宿主独立核准的一次性请求 ID，绑定目标目录的设备号、inode 和属主。执行器仅从固定父目录按文件描述符删除该应用的空目录。遇到内容、挂载边界或资源身份变化停止处理，业务数据仍由 app-init 原有契约管理。

应用操作授权文件位于既有维护状态目录 `application-lifecycle.json`。没有已安装的独立可信控制器和 root 登记时不可用。应用业务清单、Web 管理员会话、仓库权限、HostOps 诊断凭据及旧维护策略均不赋予此域权限。既有维护 daemon 在独立授权登记可用时加载应用专用 Unix socket，父目录由 root 持有，目录搜索和 socket 访问通过 ACL 精确授予专属控制器账户，仍校验 peer UID。旧 socket 拒绝应用协议。可信运行时提供仅 root 本机可执行的 `authorize-app-lifecycle` 登记替换入口。它仅接受结构化数据、要求策略修订递增，并保留撤权代次以阻止复用。此阶段未在宿主布设授权文件或建立控制器账户，应用写操作和可信安装仍待交付。生产控制器须使用专属账户；普通 Agent 与它共享 UID 的配置无法成立。

## Agent Service 控制器桥

现有 Agent Service 在实机以无登录 shell 的 `_baseagent` 身份运行。其主组还有 `_basetrial` 成员，应用特权 socket 因此限定账户 ACL 及 peer UID。不会借主组传递授权。控制器桥的独立短期凭据由宿主所有者登记，使用受保护配置中的摘要核对。写请求必须声明预期的仓库、环境和注册代次。控制器先核对它们与委托一致，再从宿主登记派生实际授权范围和策略修订。请求发出后连接中断或回执标识不符时，客户端返回结果未知，保留原请求标识用于对账。可信入口提供 root 本机 `authorize-agent-delegations --grants FILE`。写入前核对当前根策略的版本、环境代次和能力范围，只有专属控制器可以读取摘要文件。空列表可撤销全部转发凭据。独立校验、已登记业务代次核对及本机 socket 转发已接入现有 Agent Service 的 `POST /v1/hostops/application-lifecycle`，调用 HostOps 前释放业务数据库事务。app-init 提供 `--hostops-service-status web --hostops-delegation-file FILE` 只读诊断。首次业务登记、应用凭据绑定与 Preview 来源登记已复用现有 Agent 事务，分别绑定宿主独立批准的请求 ID。Agent 登记、发放专属凭据、登记来源、暂停领取、排空和注销均在宿主策略锁的保护下重新核对当前授权，授权撤销与业务写入串行。转发服务写操作同样在策略锁保护下核对委托，执行器拒绝在控制器已经断开后才开始的写操作。代次与批准不符时回滚，凭据写入不返回共享 controller token。app-init 的失败卸载恢复可选用 `--restore-lifecycle --repo OWNER/REPO --confirm-repository OWNER/REPO --hostops-delegation-file FILE --hostops-operation-id UUID`。先预检该操作的宿主授权，再保存操作标识和提交；同一标识用于恢复中断。该路径不读取共享控制凭据。初始化、卸载写路径与自动化运行时安装仍待接线。

Agent 注册响应中断时，`--hostops-agent-status --repo OWNER/REPO --hostops-generation N --hostops-delegation-file FILE` 使用原始登记请求标识查询业务记录。服务核对 Forge 实例、应用和代次。接口明确返回登记不存在或当前状态，查询本身保留本地应用清单。

普通初始化使用 `app-init --gitea --hostops-init-profile PROFILE`，沿用现有仓库、域名和应用管理员凭据输入。Preview 的 `registration_ids` 还需包含宿主预先批准的 `prepare` UUID。端口只能取 HostOps 批准的 Main/Preview 端口对。初始化部署、Agent 登记及自动化配置继续使用原资源清单，固定准备操作拒绝认领没有账本归属的既有自动化目录或凭据。控制器核对应用专属 Agent 凭据，拒绝把公共 Agent 控制凭据写作应用 Forge 凭据。准备操作只写固定系统目录中的应用专属资源，启动任务继续核对受信制品。

普通卸载后的重装可在首次宿主授权时登记后继代次。各环境的 `successors` 是按代次排列的已批准 scope 与提前生成的推进 UUID，后继沿用原端口、服务账户和应用范围。重装使用新配置并追加 `--hostops-previous-profile OLD_PROFILE`。旧配置的各环境通过 `advance_id` 指定已批准的操作。应用先验证业务卸载状态和后继委托。HostOps 验证旧任务已经注销及旧定义已经移除，再在现有账本原子推进。中断恢复按环境查询，已经推进的环境直接复用。彻底清理仍要求独立的数据删除授权。

首次授权可同时预置独立的彻底清理许可。许可绑定注册代次、资源、请求 ID 和既有资源的设备、inode、属主，或明确的缺失预期。Agent Service 只在同一代次确认为已注销后转发清理请求，维护服务核对 Main/Preview 的专属系统任务均已注销，再执行实际资源预检。资源身份改变时原许可失效。

## 可信维护入口的升级与回滚

`deploy/hostops/install_maintenance_entry.py` 只替换既有维护服务入口。核对当前 root 保护文件与旧策略的入口摘要，验证宿主所有者从独立可信发布渠道核准的新摘要及递增发布代次，在重启既有维护服务前持久保存旧入口和旧策略。通过进程启动时取得的入口摘要验证新进程。失败时恢复旧入口和旧策略。进程中断后的 `rollback` 使用 root 保护的日志，遇到其他管理员变更则拒绝覆盖。应用服务不在该升级的启动范围内。

宿主所有者须按现有发布授权流程独立核准安装器和候选入口。用系统 Python 隔离模式执行已放入可信位置的安装器。候选入口文件只作为数据读取，摘要匹配后才放入 root 保护目录。普通应用 PR、CI 或升级调度无法调用此入口。已有维护服务的策略、账本、依赖及 launchd 定义沿用现状。当前只验证了隔离事务，未在宿主启用新入口。

现有 Agent Service 已按独立授权升级时，可用 `upgrade --agent-runtime-sha256 SHA256` 随维护入口更新维护策略中的 Agent 指纹。安装器核对 root 所选的服务代次、Unix socket 对端的专属服务账户和健康接口报告的运行指纹。这一参数只更新维护策略，Agent Service 的上线与回滚仍由其现有安装流程处理。维护入口更新失败时，原维护入口和策略一并恢复。如果策略另有变更，回滚会保留现场并要求核对。

宿主所有者可用 Agent 安装器的 `--rollback-from-sha256 CURRENT_SHA256` 回退。命令要求目标是 root 已暂存且全量摘要匹配的历史制品，进入安装锁后再次核对当前制品确为 `CURRENT_SHA256`。已有维护回执记录独立授权的切换时，公共自动升级器会保留该运行制品，直到 Preview 的指纹离开上一代。指向其他候选的常规调度仍按既有条件校验。

```bash
sudo /usr/bin/python3 -I /path/to/verified/install_maintenance_entry.py upgrade \
  --entry /path/to/approved/maintenance.py --approved-sha256 APPROVED_SHA256 --generation RELEASE_GENERATION
sudo /usr/bin/python3 -I /path/to/verified/install_maintenance_entry.py rollback
```

自动化运行时材料通过同一个管理员安装器的 `stage-automation` 子命令预置。宿主所有者独立核准整个 JSON bundle 的 SHA-256。bundle 只接受固定的 `app_coordinator.py`、`delivery_lane.py` 和 `merge_refresh.py`，内容为 base64。安装器只校验并原子存放材料，脚本执行及应用注册另走已授权的生命周期入口。若已存代次内容不一致，安装器拒绝覆盖。

维护服务在替换三项固定 Agent 运行凭据前，将原 inode 和已同步到磁盘的新 inode 写入现有私有回执数据库，绑定应用、授权修订、代次、资源角色及预批准的准备请求。原子替换完成并核实后提交登记。中断时仅同一请求可根据已登记的两个 inode 恢复。彻底清理仍需要原清理授权，并核对本代次已提交记录或原先独立批准的 inode。旧版本没有记录的替换无法自动认领。

应用授权只规定应用身份、环境、代次和操作。新建 Agent 任务服务使用宿主受信的当前制品，旧登记中的 runtime 字段保留读取兼容，但不参与选择。已安装定义的重试或注销继续按其原绑定验证，不受后续宿主升级影响。

共享 Agent 定时升级仍要求可追溯的 Preview 提交和精确制品摘要。升级器与维护入口安装器、生命周期操作共用策略锁。切换前保存可恢复记录，候选通过健康及摘要验证后才原子更新宿主信任，独立记录审计结果。若中断，下一次调度恢复原选择和原服务定义，或确认已经提交且健康的候选。已经发生的宿主摘要漂移须由宿主所有者初次核验当前制品并修复信任，日常生命周期权限没有该入口。升级流程不修改应用授权、凭据或注册代次。

应用自动化模板只在 Preview 注册。宿主登记绑定已批准的自动化材料摘要、现行 Agent 制品摘要和本机 Gitea API。运行时用固定的 poll、project、coordinator 角色生成系统任务，保持独立的非 root 运行账户。模板安装读取受保护制品，核对已经准备的应用专属凭据路径，启动过程中不以 root 执行协调器或应用代码。

## 实施检查点

执行前核对 Gitea 最新 Preview 和共享文件在途候选。先完成阶段专项与两轮源码审查，再送精确候选。候选源码、实际部署、宿主可信安装和实机验收分别记录。Lifecycle Probe 保留用于实机测试。

### Lifecycle Probe 首次联合启用

一次性管理员入口 `deploy/hostops/activate_probe_hostops.py` 仅接受独立批准的候选材料清单摘要及运行中的上一代 Agent 摘要。材料来自精确候选 tree。入口先校验制品、当前和已知良好的代次、维护进程、LaunchDaemon、已有业务注册。所有候选执行文件均在校验后进入 root 私有目录。

入口暂停现有 Agent 升级定时任务，再短暂停止 Agent 进程的任务接收，核对租约和执行器子进程。繁忙时恢复原调度。空闲时更新现有 Agent、维护入口和升级器，并仅登记 Lifecycle Probe。通过实际 Unix socket 核验制品、Probe 只读操作及跨仓库拒绝后，重新开放任务接收。终端只显示阶段及状态。委托凭据由应用账户保存到私有配置目录。

任一提交前阶段失败，入口使用持久事务记录恢复原制品选择、服务定义、维护策略、执行器及升级调度。进程遭强制终止时，用相同候选材料和两项独立核准摘要重跑入口并加 `--recover`。已经完成配置、只剩开放任务接收的事务从该阶段继续。正常启用无需重新启动 Mac mini。安装器测试和精确候选回执之外，宿主切换及完整生命周期仍需实机核验。
