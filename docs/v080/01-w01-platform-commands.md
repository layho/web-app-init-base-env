# V0.8.0 W01 · 平台命令适配与授权前真实预检（QG01 盘点）

执行任务：#299。父计划 #279。本文件登记外部命令盘点结果与收敛契约；
机器可执行基线为 tests/fixtures/platform_call_sites.json，由
tests/test_platform_registry.py 强制：新增未登记的 subprocess/os 调用将失败。

## 1. Soak A 事故复现与根因（真实 Mac mini）

- 宿主：layhos-Mac-mini.local，Apple M4，Darwin 24.6.0（macOS 15.7.4，24G517）。
- 复现（2026-12-05 实测）：

| 命令 | 退出码 | stderr |
|---|---|---|
| `ps axww -o 'user:32=,command='` | **1** | `ps: user:32: keyword not found` |
| `ps axww -o 'user=,command='` | 0 | — |
| `ps -p <pid> -o 'uid=' -o 'lstart='` | 0 | — |

- 根因确认：GNU `ps` 的字段宽度修饰符（`user:32=`）不是 BSD 关键字；macOS BSD ps
  直接以 exit 1 拒绝。前序 launchd 预检通过、`/bin/ps` 失败与假设一致，本表为最小复现证据。
- 修复：平台适配器 `app/platform_adapter.py` 只允许 BSD 兼容关键字
  （`[a-z][a-z0-9_]*=?`），GNU 宽度形式在进入进程前以 `CommandFailure(classification="parse")`
  拒绝；`ps_snapshot/process_identity` 只发出 `-axww -o user=,command=` 等可移植形式。
  已消费方：`deploy/hostops/preview_observer.py::macos_process`（本包收敛，最小改动）。

## 2. 首批命令盘点结论

| 命令 | 生产调用点 | 结论 |
|---|---|---|
| ps | `deploy/hostops/preview_observer.py`、`deploy/hostops/activate_probe_hostops.py` | BSD 形式。首次启用只读取现有 Agent Service 主进程的暂停状态 |
| pgrep | 无 | 不新增；需要时走适配器 |
| stat | 无外部调用（均用 `os.stat/lstat/fstat`） | 维持标准库 |
| sed/grep/find/date/timeout | 无外部调用（标准库/正则实现） | 不引入 |
| readlink/realpath | 无外部调用（`os.path.realpath`、`Path.readlink`、`os.readlink`） | 维持标准库 |
| launchctl | host_service_console、manual_pr_actions、agent_service/install、hostops/install、hostops/service_recovery、macci/install-application-main、macmini/release | 全部固定 argv、Darwin 专用、各自封装超时与错误；已登记，逐步收敛。pr_tracking 不再 kickstart 回执发送器 |
| chmod +a / chmod -N / ls -lde | agent_service/install、macos_ipc_probe | BSD ACL 专用；已登记 |
| id -G | macos_ipc_probe | Darwin 专用；已登记 |
| codesign / sysctl | agent_service/install、preview_observer、app/host_resources.py | Darwin 专用；已登记。资源采样只用 hw.memsize、hw.ncpu、kern.boottime |
| docker info / docker buildx ls | app/network_center.py | 固定 argv、无 shell、超时 4 秒；只读查询本地 daemon 与 builder。缺失或退出码 127 记为未配置，不创建 builder，不改 daemon 代理，命令输出正文不入库 |
| git merge-tree / commit-tree / rev-parse / show / hash-object / read-tree / update-index / write-tree | deploy/macci/merge_refresh.py | 固定 argv、单项超时；候选阶段从精确 base+head tree 投影 PR 的规范目标版本到 release_notes.json，再生成带双亲的确定性 commit/tree；临时 GIT_INDEX_FILE 与原子临时文件，错误、版本跳跃或缺失对象失败关闭；不在 GET 路径执行 |
| dig +short @1.1.1.1 | `deploy/app-init/app_init.py` | 新建域名首次验收时绕过本机负缓存；仅解析 hostname，curl 仍固定 argv 且使用 HTTPS，不关闭证书校验 |
| launchctl bootstrap/bootout/kickstart | `deploy/app-init/app_automation_install.py` | 每应用轮询器、project 桥、精确候选协调器的固定 LaunchDaemon 安装；root-only，输入不是浏览器参数 |
| chmod +a / `chmod -R +a` | `deploy/app-init/app_automation_install.py` | 仅对应用工作区授予 `_basepreview` 与 `_basecodex` 最小 ACL；路径来自固定 project id |
| chmod +a / chmod -N | `deploy/app-init/maintenance.py` | 私有维护 IPC、委托文件及身份已校验的应用工作区；仅新工作区添加项目桥的继承读取权限 |
| git fetch / push / merge-base | `deploy/app-init/app_coordinator.py` | 只推进已在 exact-candidate 回执中绑定 head/base/merge 的候选；固定仓库与 token 文件，不使用浏览器输入。源码变更后 `os.execv` 以同一解释器和原 argv 重新进入协调器，不引入新的命令参数。页面模块另用同一 `git` 入口读取已安装的基座 preview，不新增 git 参数 |
| ps -p | `deploy/app-init/app_coordinator.py` | 只核对 `logs/web.pid` 中的一个 pid：`/bin/ps -p PID -o uid=,command=`，超时 5 秒。uid、检出路径和 `uvicorn app.main:app` 三者都匹配才发送 SIGTERM。过期 pid 不发信号，不扫描全部进程 |
| chmod +a / ls -lde | `deploy/app-init/app_coordinator.py` | 仅当 Main 检出或其 `app-init` 父目录、`.app-init.json` 对项目桥不可读时，给 `_basepreview` 增加一条非递归 search 或 read。不改 mode，不跟随符号链接，不授予写入。应用初始化在启动项目桥之前调用同一函数 |
| ps -axww | `deploy/app-init/upgrade_scheduler.py` | 协调器文件字节更新后，只向 argv 精确等于该 `coordinator.py` 且 uid 为当前用户的进程发送 SIGTERM；固定 `/bin/ps` argv，超时 5 秒，不读取其他进程环境 |
| git fetch / push 进程组 | deploy/macci/merge_preview.py、runner.py、publish_main.py、merge_application.py | 只有网络 git 单独成会话。协调器、主分支发布器和派生应用发布器在 SIGTERM 时回收已记录的会话；装不下的 fetch/push 不启动。本地 git 与 Docker 构建/测试留在调用方进程组，超时只结束直接子进程 |

完整调用点基线：tests/fixtures/platform_call_sites.json（生成自 app/、deploy/、scripts/，
排除测试文件；键为规范化后的调用行内容而非行号，上游合并的行位移不产生噪音，新增/删除/编辑
调用行才失败）。每个现有调用点按「已记录、受保护窄范围」处理；新增调用点必须登记并通过
适配器契约（固定 argv、无 shell、超时、stderr 截断、统一失败分类），否则
test_platform_registry.py 失败。

## 3. 统一失败分类契约（adapter 输出）

- `os_error`：可执行文件缺失/无法执行（OSError）；
- `permission`：EACCES/EPERM 或 stderr 含 permission denied / operation not permitted；
- `timeout`：超时（含部分输出 stderr 截断）；
- `nonzero`：非零退出码（携带 returncode 与 stderr 尾 400 字节）；
- `parse`：非法参数（如 GNU ps 宽度）或输出不符合请求字段；
- `output_drift`：输出行数与字段数不一致。
禁止 shell=True；禁止把 ps 格式串交给调用方。

## 4. 授权前真实预检（QG02 范围登记）

- W01 交付预检样本：Soak A ps exit 1 复现（§1 证据）；错误参数/权限/超时/非零退出/
  输出漂移正反例（tests/test_platform_adapter.py）。
- 受权清单绑定：后续 W09 安装/维护脚本最终版本须绑定精确脚本摘要、依赖摘要、目标、
  权限、有效期、操作范围、检查点与证据（W09 实施，本包冻结契约字段）。
- Linux：按 #278 平台矩阵在真实/等价授权环境验证；Docker/mock 不替代 Darwin 实测。
  本包当前仅收敛 macOS 已证调用点，Linux systemd 调用点（install.py systemctl）已登记待矩阵验证。

## 5. 未验证项

- Linux 真实支持矩阵（发行版/架构）尚未确认，systemctl 路径待对应实机验证；
- 其余 100+ 已登记调用点未逐行迁移到适配器，属于后续工作包逐步收敛范围（本包不重写维护入口）。


## 新增调用点（V0.8.0 队列死锁修复）

`deploy/macci/runner.py::advance_preview_before_test` 用已登记的 `run_process_group` 在独立会话中运行已安装的预览协调器，超时取协调器共享预算。预检传入 `check=False`，标准输出和标准错误写入独立临时文件后再读取结论。退出码为 0，或文本含 `Preview coordinator blocked` 或 `preview gate` 时视为正常等待并继续测试；超时、崩溃或其他非零退出才推迟新候选。成功后的协调器触发仍使用默认 `check=True`，把任何错误当作可重试，不把等待态当成触发成功。


## 新增调用点（Gitea 迁移）

`app/release_acceptance.py::contains` 在 Gitea provider 下用本地 `git merge-base --is-ancestor` 判定祖先（可信本地路径，不访问外网），已登记平台调用点基线。

`app/main.py::deployed_version_metadata` 的 Git 读取通过 `run_git` 固定 argv 执行 `git cat-file -s` 和 `git show`，仅由既有后台同步器预计算；普通 API GET 只读取快照。调用有 2 秒超时、大小上限和 SHA/版本校验，调用点已登记平台基线。

## 新增调用点（预检只读）

`deploy/hostops/artifact_precheck.py` 只有一条 `subprocess.run`。argv 固定为 `/usr/bin/git`，不经 shell。它只执行 `rev-parse`、`cat-file -t`、`merge-base --is-ancestor`、`diff --name-only` 和 `config --list`。没有安装、切换、fetch 或 push。

`deploy/hostops/retry_install.py` 有两条 `subprocess.run`。一条 argv 固定为 `/usr/bin/git`，只在安装时执行 `ls-tree` 和 `archive`。另一条 argv 固定为 `/usr/bin/tar -x`，把回执树展开到受信目录。不经 shell，不 fetch，不 push。运行时只读取已核对的受信副本。

## 新增调用点（宿主资源采样）

`app/host_resources.py` 在 Preview Web 进程内每 5 秒只读采集 Mac mini 资源。一条 `subprocess.run` 固定 argv、无 shell、超时 2 秒，只调用 `/usr/sbin/sysctl`、`/usr/bin/vm_stat`、`/usr/sbin/netstat`。CPU 用 libSystem `host_statistics`（本机没有 `kern.cp_time`）。非 Darwin，或发现 `/.dockerenv`、`/run/.containerenv`、容器 cgroup 时拒绝采样，不把容器计数当作宿主。签名心跳里的 `cpu_percent` 仍保持为空。

| 命令范围 | 调用点 | 限制 |
| --- | --- | --- |
| macOS 切换探测和既有迁移入口 | `scripts/activate_gitea.py::Mac.run` | 无 shell argv，限定 PATH、关闭 stdin，探测和迁移分别限时，失败阻断 |
| 配置替换进程、BSD `cp -p` | `scripts/activate_gitea.py::Mac.replace` 及其固定 Python 子程序 | 以目标配置所有者身份运行，经 stdin 传入配置，分别限时 30 秒和 10 秒，按清单核对结果摘要 |
| Gitea 本地 refs 计划 | `scripts/forge_switch.py::plan` | 调用同仓库固定 `forge_cutover.py plan` 子命令，保留原退出码。该路径只计算计划，不执行 push |
- `scripts/forge_switch.py`：`subprocess.run(` —— 临时/维护窗口的 forge 切换工具（Grok/Codex 交付），只经受信绑定调用；已登记到平台调用点基线，正式切换窗口再复核其参数与身份。

- `deploy/app-init/app_init.py`：安装阶段只对清单中的精确应用服务执行固定 `launchctl` 子进程；卸载首先调用公共生命周期 API 隔离任务来源/领取、排空执行和候选，再注销 Agent 注册与代次绑定的自动合并授权。调度器通过应用目录内固定 `upgrade_scheduler.py lifecycle` CLI；Agent Service 通过固定本机 Unix socket 和 generation-bound HTTP 路由。身份绑定 provider、规范化 Forge API 实例、仓库和环境；请求及逐阶段 operation UUID 先持久化到私有应用资源清单，超时后通过原 UUID 查询/重试。任何公共服务状态、排空计数或凭据撤销不确定时，卸载在停止/删除本地资源前失败关闭。没有直接编辑共享登记文件/数据库，也不使用旧的 generationless 注册/注销入口。API 具体交付状态以 #513 与精确 Gitea PR/Actions 为准；代码在对应公共 API 未部署时不会宣称自动化初始化完成。

- `scripts/activate_gitea.py`：`subprocess.run(` ×3（受信启动上下文的一次性激活工具，参数与身份在维护窗口核对）；`scripts/forge_switch.py` 同上登记。

- `deploy/agent_service/project.py`：`proc = subprocess.run(` —— Quality Guard 受信子进程（固定 argv `python -I -B -c <runner>`，解释器取 `APP_VERIFY_PYTHON` 或服务 Python，cwd=被检工作区，env 经前缀白名单清洗后注入 `VERIFY_ROOT`/`PYTHONPATH`，超时 1800 秒）；stderr/stdout 只取尾部诊断，不重放 shell。


- `deploy/agent_service/executors.py`：可信执行器安装器（仅 root）。`subprocess.run(["/bin/launchctl", ...])` 只对固定 label 执行 bootout/bootstrap；`os.execve` 在 drop 到 `_basecodex` 后以固定 argv 启动 Agent Service executor，不执行 shell、不接受调用方参数。该工具不进入服务运行路径。

- `deploy/agent_service/release_upgrade.py`：已审 Preview 制品的根切换任务。唯一外部命令入口是 `_run` 里的 `subprocess.run(args, ...)`，argv 为列表，不经 shell。它只调用固定的 `launchctl print/bootout/bootstrap/kickstart`、带本次 checkout `safe.directory` 的 `git`，以及摘要核对后的 `/usr/bin/python3 -I` 安装器。执行器正忙、摘要不符或提交者不是协调器时拒绝切换。

- 执行器 hardening（PR #93）：`check_and_commit`、集成合并、祖先判断与后置检查脚本均 pin `safe.directory=<task checkout>`；检查脚本位于固定代次目录 `/usr/local/libexec/base-agent/<digest>/check.py`（root 0555），执行器用户可读执行。Grok 执行器使用 `workspace` sandbox profile，避免 `strict` 在 `/var/run/docker.sock` 指向其它用户 home 时拒绝启动；工具白名单/禁 web-search/禁 subagents/MCP deny 保持不变。

## App-init Gitea installation (W09 app-init)

The legacy app-init installer uses terminal administrator authentication for
elevated resource operations. Read-only checks for an existing authorization
use the fixed noninteractive sudo form. Captured output and caller timeouts
apply to both modes. The #515 lifecycle protocol replaces these call sites as
fixed operations become available.

The HostOps application lifecycle start, stop and restart operations use the fixed system
launchd domain and a registered, derived app service label. It rechecks the
policy, verified plist, and loaded non-root service identity before invoking
launchctl and verifies the resulting service state afterward.

HostOps purges approved app resources with a fixed isolated system Python
program running as the registered non-root resource owner. The executable
and program are fixed. It receives a checked directory descriptor and a
resource identity derived from the host policy. Workspace traversal is
bounded and rejects filesystem boundary changes. Root removes only an
empty verified top-level directory from the application partition.

The host-owner maintenance entry upgrade invokes only the fixed existing
maintenance LaunchDaemon. The candidate bytes must match an independently
approved digest. It checks the running entry identity and restores the
previous trusted entry and policy on a failed activation.

The public HTTPS verification path uses `/usr/bin/curl` with `--noproxy '*'`
because newly mapped Cloudflare hostnames can fail TLS through a host proxy.

New applications use `upgrade_scheduler.py lifecycle register` with a stable
request UUID. The scheduler returns the registration generation and exact
authorization status. Agent Service enrollment, credential issuance, source
registration, recovery, and uninstall use its generation-bound lifecycle
routes; every side-effecting request has a persisted idempotency UUID. The
legacy register/unregister fallback is intentionally absent. A missing or old
public runtime leaves the app-init checkpoint pending and prevents a successful
Gitea automation completion.

`deploy/app-init/upgrade_runtime_auto.py` still has two external commands:
`git clone` of one named ref, and the reviewed `install-upgrade-scheduler.py`.
The installer arguments are built in a list. Preview is selected only after an
exact-candidate receipt; a missing receipt does not start either command.

`deploy/app-init/app_automation_install.py::write_plist` checks an unchanged
application LaunchDaemon with a fixed `launchctl print system/<label>` call;
it only skips rewriting/restarting an identical plist when that app-scoped
service is active. A missing/inactive service follows the existing bootstrap
recovery path. No shared service label is queried or restarted by this check.

The #515 first HostOps activation wrapper runs fixed macOS launchd operations on the
existing Agent, executor, upgrade timer and maintenance labels. It invokes the system
Python with digest-verified Agent/maintenance installers. The other Python invocations
drop to the Agent Service or Probe operator account for a read-only lease query or
private profile publication. No request data can select a command or a launchd target.
