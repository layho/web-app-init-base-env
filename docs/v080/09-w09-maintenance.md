# V0.8.0 W09-A · 宿主特权维护服务与一次授权（P0 子交付一）

执行任务：#306 P0 子项。父计划 #279。前置 W01/W02/W05 已合并。
本子交付为受保护维护闭环；凭据槽位与可信录入（W09-B）与 W08 凭据 UI 接口（W09-C）为
后续有序子 PR，如实标注边界。

## 1. 交付组件

| 组件 | 路径 | 说明 |
|---|---|---|
| 受保护维护服务 | deploy/app-init/maintenance.py | 根身份 LaunchDaemon；固定白名单；peer UID（Darwin xucred / Linux getpeereid）+ 策略 + 事务账本三重校验；审计 JSONL |
| 服务定义 | deploy/app-init/service/com.layho.base-maintenance.plist | 已钉摘要 PLIST_DIGEST；RunAtLoad/KeepAlive；日志入私有状态目录 |
| 一次授权 | `authorize --uid … --admin-uid …` | 校验钉定摘要 → 暂存可信运行时 → 安装 LaunchDaemon → 引导策略/账本 → 真实 socket 健康验证 |
| 对账 | `reconcile` / `status` | 期望 vs 已安装 vs 运行代际与健康；只读 |

## 2. 固定操作白名单（无 shell、无任意路径、无用户可写脚本）

- `diagnostics`：七个 system 域固定 launchd 标签的只读 `print`（输出截断 800 字节）。
- `health_check`：同上 + 代理运行时健康（固定 SOCK/摘要）。
- `service_restart`：仅 RESTARTABLE 固定集合（agent、codex-executor、macci、preview-merge、
  main-publish、receipts、hostops），`launchctl kickstart -k system/<label>` 固定 argv；
  保持各服务原运行身份。
- `agent_runtime_switch`：仅当策略中已授权 `agent-runtime` 摘要、且现场摘要匹配时，
  复用固定安装器 activate（重启+健康验证+known-good 记录）。
- `agent_runtime_rollback`：回到 known-good 代际，同样经 activate 事务；无 known-good 拒绝。
- `permission_repair`：仅 agent-socket 组件，复用已评审的 measure/plan/add_user_search
  序列（固定服务 UID 498/499），未经批准的 step 拒绝。

## 3. 信任与防滥用

- 请求校验：schema/transaction_id(UUID)/action/component/policy_version/nonce/时间窗
  （max_request_ttl=300s，created_at 未来容差 30s）；peer UID ∈ authorized_uids；
  组件-动作配对固定；重放 = 账本主键冲突原子拒绝；拒绝与崩溃都写审计。
- 策略/账本/审计均在 /private/var/db/base-maintenance（root 0700/0600）；socket
  仅作传输（0666），一切请求按 peer 身份与策略重验；不保存密码、不提供任意 shell。
- 授权即最小面：authorize 记录 admin uid + 指定授权 uid + root；policy 修改、扩大
  范围、信任锚变更仍需真实管理员操作（本服务不自批）。
- MAINTENANCE_TEST 仅放宽单元测试状态目录的 root 属主检查；生产 serve/authorize
  始终要求 root。

## 4. 测试与验证

- tests/test_maintenance.py：策略往返/非法策略、请求拒绝矩阵（身份/版本/动作/组件/
  过期/TTL/UUID/nonce/配对）、重放原子拒绝与审计、固定注册表派发、真实 Unix socket
  往返（peer uid == 当前 uid，账本落账）、无授权摘要拒绝切换。全部 7 项通过。
- 全量 pytest 与 registry 守卫随 PR 记录；正式 MacCI 回执待队列。
- 浏览器验证不适用（宿主后台服务）；真实 root 授权与 LaunchDaemon 安装属于
  W16 #313 实机验收的一次管理员操作，本子交付不自行执行。

## 5. 未验证项（如实登记）

- authorize 的真实 root 执行、LaunchDaemon bootstrap、跨 UID socket 请求、重启后
  服务存活与代际对账，待 W16 实机矩阵（一次必要管理员授权）验证；
- permission_repair 的固定 UID（498/499）沿用实机测量值，跨主机映射由 W00 冻结
  契约在 W09-B/W16 按宿主对账；
- gui/501 域公共 Web 重启不在此白名单（保持既有管理员路径），如需纳入走策略变更授权。
