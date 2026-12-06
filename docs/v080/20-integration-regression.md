# V0.8.0 长任务 C 集成回归

规格见 [#279](https://github.com/layho/web-app-init-base-env/issues/279#issuecomment-7450776846)。取样时 Main 为 `a6956662e9435da5d80ecc5996298d56a5ca5dbf`，集成测试基线为 Preview `5097d04a7e550cae27499ef40d7bcceb6e66b519`。历史实机交付证据见 [W16 验收记录](16-w16-acceptance.md)。本次回归未修改已有勾选，以下结果仅适用于本分支和记录中的测试环境。

| 任务 | 验证内容 | 边界 |
| --- | --- | --- |
| C0 累计验收 | 真实 Web 提交函数和发布器，临时 Git DAG 与裸仓库。核对精确候选、基线、50 项上限、功能去重、schema、并发幂等、基线变化替代，以及本地推送发生但回执未写入时的对账。 | GitHub API 由 fixture 提供。所有 ref 写入临时裸仓库。 |
| C1 macOS 更新与 Web | macOS 原生 Bash、Git 归档、实际 pytest 子进程、`env -i`、当前 UID、规范化临时路径和 Unix Socket。覆盖 setup ERROR、SIGTERM、空测试集、失败身份白名单、敏感输出不进入回执和临时日志清理。真实 curl 检查服务运行 SHA、前端构建 SHA、资源、健康及未登录边界。真实 Chromium 在隔离 Web 验证登录、刷新和再次打开更新记录。 | 健康门禁的故障 HTTP 响应由 loopback fixture 提供。关联回滚套件用实际 Git 和文件恢复，服务监管为 fixture。当前普通进程 UID，未切换受保护 launchd 服务。 |
| C2 会话与通知 | Unix Socket 上启动、停止和恢复真实 Agent Service，验证停机不可用、消息跨进程持久化、分页游标和已结束租约拒绝。两次独立通知进程共享临时 SQLite，验证结果未知持久化、凭据代次更新、重复入队去重和取消后不再投递。 | 通知发送端为模拟，未联系真实供应商。会话检测使用同一台宿主的隔离进程。 |
| C3 生成应用 | 真实 app-init 生成器、独立 SQLite、应用健康入口、Git 追踪的业务模块保持、真实监听端口占用与避让、生成元数据与双环境规划。 | 双环境生成契约当前预期失败。未开通数据库实例、域名或公网路由。 |

## C4 首批仓库服务适配

基于 Preview `aedce9670ed52078a6642fd3bb805e38d02a2dc0`。新增 `app/forge_provider.py` 提供受信的实例、仓库、环境、凭据引用与 HTTPS origin 绑定，以及仓库读取、Issue 分页和单次 Issue 发送。GitHub 经既有 Clash 路由与预算。Gitea 兼容客户端直连已配置的 HTTPS origin；私有 CA 由受信装配入口传入。调用者仍须执行现有业务授权和协议验证。[C4 规范](https://github.com/layho/web-app-init-base-env/issues/310#issuecomment-7451645028) · [Gitea API](https://docs.gitea.com/development/api-usage/) · [GitHub Issue API](https://docs.github.com/en/rest/issues/issues)

读请求限定重试次数、退避预算和单次连接超时，并尊重限流窗口。下一页和 Issue 链接依据原绑定生成。写调用至多发送一次；失败区分未发送、被拒绝和结果未知。即使截断响应可解析为 JSON，声明长度与实际字节不一致仍视为结果未知。接线方须复用业务 outbox 保存操作和可信身份，结果未知后先读取核对。关键读取直接请求 provider。

| 调用面 | 现有入口与接线缺口 |
| --- | --- |
| Web 与反馈验收 | `app/github_budget.py`、`app/release_acceptance.py`、`app/feedback_delivery.py`。首批复用预算 transport，Web 写路径仍用现有实现，#313 验收幂等由原负责人处理。 |
| Agent 与 MacCI | `deploy/agent_service/project.py` 的 `gh` 调用以及 `deploy/macci/runner.py` 的 REST/运行副本。待原负责人接线，并保留精确候选证据门禁。 |
| 合并发布与更新器 | `deploy/macci/merge_preview.py`、`publish_main.py`、`deploy/macmini/manage.sh`。Git HTTPS/SSH 和安装副本仍使用原实现。 |
| 派生安装、升级与制品 | `deploy/app-init/app_init.py`、`bootstrap.sh`、`upgrade_pr.py`、`upgrade_runtime_auto.py`。显式文件清单和宿主副本摘要须随实际接线更新，raw/codeload 和 Git 传输留待接入。 |

macOS 命令 `TMPDIR=/private/tmp python -m pytest -q tests/integration_v080/test_forge_provider_contract.py tests/test_github_proxy.py tests/test_release_acceptance.py`，52 项通过。真实公开 GitHub 仓库经 Clash 读取成功，默认分支为 `main`。Gitea 契约由真实本机 TLS 与合成 API 测试，覆盖证书错误、重定向、429/503、截断响应、响应丢失后读回和写后不重发。实际 Gitea 版本、认证和真实写路径仍待获准测试仓库验证。首批未切换生产消费者或安装运行时。

### C4 候选读取补充

GitHub 候选读取绑定仓库和目标分支，要求开放且可合并的 PR，核对测试合成提交的有序父提交、树 SHA 以及来源和基线的当前 ref。来源分支在查询间移动或被删除时拒绝旧候选。它只返回本次以非缓存 HTTP 获取的证据，正式队列仍需在执行前后复核候选和可信回执。当前 Gitea 路线明确返回候选能力不可用，待获准实例验证等价证据后接入。[GitHub PR API](https://docs.github.com/en/rest/pulls/pulls) · [Git ref API](https://docs.github.com/en/rest/git/refs)

候选的 PR、合成对象与两个 ref 共用一份 12 秒读取预算。各阶段与重试只用剩余时间，迟到或不完整的读结果不会作为有效候选。底层 socket 仍有自己的单次空闲超时，不把读取预算视为强制终止底层 DNS 或套接字的机制。相同专项命令已通过 63 项。经 Clash 匿名读取真实 #457 得到 Head `878e7be563cdcb3f6ff9a6031fb4a6acf9cc7dd9`、Base `aedce9670ed52078a6642fd3bb805e38d02a2dc0`、Merge `079d62007b7dbe18ca41808f5ff6caa9046dcf29` 与 Tree `29999fd6bcfb518deb79cb96958ba435a7945587`。

### Gitea P0 实机与迁移工具

本机安装的 Gitea 28.4.0 经 `127.0.0.1:3000` 正常响应，匿名用户接口返回 401。公网域名默认连接一度超时，随后匿名 IPv4 HTTPS 检查返回相同版本与 200，外部身份尚未验证。Forge 客户端在明确受信配置时使用精确 IPv4 回环 HTTP，展示链接仍使用独立 HTTPS origin；回环失败不会自动切到公网或代理。

在既有专用仓中自动完成 Issue #5、PR #6、评论、真实 Git 拉取、归档后的 pytest、状态写入与读回、隔离 Preview 分支切换、验收记录与隔离 Main 推进。Head `3d558d491f99d82b431dcc83a126d44363d5845e`、Base `b8875f3a9195e0dad4ddb79fa3695ebb5fe336c7`、Merge `e20d4390c8acd6e3c708aca043e6055887bed454`、Tree `d0a3c71e39a6ce042034f52877a6878dee84f4ce`。两个临时发布分支末端 SHA 相同。状态使用专用测试 context，验收是隔离 fixture；正式 MacCI、真实宿主 Web 发布与用户功能验收仍待接线。同一实例 Swagger 与实测均确认状态写请求使用 `state`，响应对象使用 `status`。

专项命令 `TMPDIR=/private/tmp python -m pytest -q tests/integration_v080/test_forge_provider_contract.py tests/integration_v080/test_forge_migration_tool.py tests/integration_v080/test_gitea_host_delivery.py tests/test_github_proxy.py` 为 27 通过、1 个真实环境用例默认跳过；另以 `V080_GITEA_REAL_TEST=1` 执行该环境用例并成功。

以下命令在仓库根目录执行，目录和凭据由操作员提供。源镜像、目标镜像和测试恢复目录均应独立；凭据文件必须是同一账户所有且为私有普通文件。

```sh
python -m scripts.forge_migration dry-run SOURCE_BARE TARGET_BARE
python -m scripts.forge_migration plan-refs SOURCE_BARE TARGET_BARE
python -m scripts.forge_migration backup SOURCE_BARE NEW_BACKUP_DIR
python -m scripts.forge_migration verify BACKUP_DIR
python -m scripts.forge_migration restore BACKUP_DIR NEW_RESTORE_BARE
python -m scripts.forge_migration dry-run SOURCE_BARE NEW_RESTORE_BARE
python -m scripts.forge_migration lfs-inventory SOURCE_BARE
python -m scripts.forge_migration lfs-backup SOURCE_BARE SOURCE_LFS_OBJECTS NEW_LFS_ARCHIVE
python -m scripts.forge_migration lfs-restore NEW_RESTORE_BARE LFS_ARCHIVE NEW_LFS_OBJECTS
python -m scripts.forge_migration metadata BINDING_JSON TOKEN_FILE NEW_METADATA_JSON
python -m scripts.forge_migration metadata-dry-run SOURCE_METADATA TARGET_METADATA IDENTITY_MAP
python -m scripts.forge_migration review-metadata BINDING_JSON TOKEN_FILE NEW_REVIEW_JSON PR_NUMBER
```

真实专用 Gitea 仓执行了备份、SHA-256 校验、恢复和 Git 对账，7 个 refs 完全一致。真实 API 导出保留 Issue/PR/评论、标签、Release 与 PR head 状态中的源编号、作者和证据。元数据对账验证映射文件的 `schema`（1）、`source`、`target`，以及 `actors`（登录名到登录名）和 `records`（各资源的源编号到目标编号）；只输出差异字段和 ID。附件内容、Review 线程、其他提交状态与运行时租约/outbox 尚未归档；元数据工具没有远端导入功能。

LFS 命令扫描全部 refs 可达历史，包含在当前工作树中已删除的文件。从标准 Git LFS `objects` 目录建立归档，复制时校验对象长度和 SHA-256，恢复时重新从裸仓核对清单及对象内容。失败后应使用新的空路径重试，只有成功返回的恢复目录可用于后续对账。该工具不访问远程 LFS 服务。Gitea 专用测试仓和本机备用镜像只读扫描分别覆盖 11 与 337 个 refs，均未发现 LFS 引用。源仓全量 refs、LFS 对象获取及目标服务端读回仍需要正式切换对账。

`plan-refs` 用源裸仓提交图证明快进，区分新增 refs、目标独有 refs、受保护历史 PR refs 与需阻塞复核的分歧或标签变化。它只输出预期旧 SHA 和候选 SHA，不执行推送。用 GitHub `1d76153b` / `1dc3658a` 和 Gitea `30223614` / `e1f4b053` 的精确对象创建临时裸仓，只核对 Main/Preview 时两者均可快进。尚未检查全部 refs 的祖先计划，也未授权更新实际镜像。

元数据对账同时要求开放 PR 的来源与目标分支名称、SHA 一致，并按已归档顺序核对 PR Head 的状态、上下文、描述和映射后的作者。状态存在但格式无效、回执顺序变化或作者无法映射时返回差异。

`review-metadata` 单独归档指定 PR 的 Review 和行内评论，保留源编号、作者、原始位置以及 forge 提供的回复或解析字段。命令在读取前后核对 PR 与 Review 列表，仅在全部读取成功后写入私有 JSON。最终切换取证应在源端停写后执行。该命令不还原历史审批或验证目标 Review 是否等价。Gitea 28.4.0 专用仓 #6 已取回 1 条 Review 和 1 条真实行内评论；GitHub 端使用文档定义的按 Review 分页接口。[GitHub Review API](https://docs.github.com/en/rest/pulls/reviews)

正式切换仍受不一致的源目标阻塞。取样 GitHub Main/Preview 为 `1d76153b` / `0f06d424`，Gitea 镜像为 `30223614` / `e1f4b053`。集中窗口前须完成所有待迁移对象的范围确认、编号和身份映射、源目标一致性检查、旧写入及租约/outbox 排空、运行时配置与数据库备份、正式 MacCI/Preview 隔离演练。恢复仅在新写入端暂停并对账后重新指定唯一权威端。实际仓库没有切换。

## 可复现命令

在独立 worktree 中使用项目 Python 环境。浏览器测试需要本机 Playwright 与 Chromium，并先构建前端；缺少前提时 pytest 显示 skip。原生 Mac 测试在非 Darwin 平台显式 skip。正式 MacCI 继续使用既有无网络入口。

```sh
npm --prefix frontend ci --offline
npm --prefix frontend run build
TMPDIR=/private/tmp python -m pytest -q tests/integration_v080 \
  tests/test_deploy_script.py tests/test_macmini_acceptance.py \
  tests/test_release_acceptance.py tests/test_notify_channels.py \
  tests/test_dual_environment.py tests/test_app_init.py \
  tests/e2e/test_user_map.py tests/differential/test_api_page_consistency.py
```

macOS 15.7.4 arm64，Python 3.12.16，Node 25.8.1。离线 npm 安装、前端测试、TypeScript 和 Vite 构建通过。上述 pytest 命令报告 140 通过、3 个严格预期失败、0 跳过。Vite 测试监听端口提示、打包体积提示及两条 pytest 警告均未使对应命令失败。

另外用暂存文件生成无 `.git` 的 Git 归档，单独运行新增套件，结果为 12 通过、3 个严格预期失败、1 跳过（归档不含构建产物）。该次归档运行验证了 app-init 临时来源仓库路径；浏览器测试已在前一轮有产物的独立 worktree 通过。

## Review 后补测

以 #452 的 Preview 合并提交 `aedce9670ed52078a6642fd3bb805e38d02a2dc0` 为基线，运行 `TMPDIR=/private/tmp python -m pytest -q tests/integration_v080 tests/test_deploy_script.py tests/test_sessions.py`，本机 50 通过、4 个严格预期失败。

- 用真实 macOS Bash 执行更新器的 rollback、依赖恢复和 curl 健康门禁。隔离临时仓库中的 Git ref、前端构建 SHA 与 Python 代次恢复到上一版本，失败候选被保留并产生回滚成功事件。服务重启为可观察的本地钩子，HTTP 前端响应读取实际已恢复的文件。
- 用真实隔离 Agent Service 验证活动租约拒绝接管，进程重启后仍保留公开检查点、下一动作、待对账副作用和分页消息。第 4 个预期失败单独约束缺失旧 HEAD 时仍返回接管就绪的问题。[#124 复现记录](https://github.com/layho/web-app-init-base-env/issues/124#issuecomment-7451473818)

## 已复现缺陷和接手人

以下为严格预期失败。其它异常应作为失败暴露。修复进入测试基线后，撤掉对应标记并保留断言。

- 累计验收创建成功但响应丢失后，可选功能清单恢复导致重试误判为发布基线变化。请累计验收生产链负责人核对授权事实比较和幂等重放。[#313 复现记录](https://github.com/layho/web-app-init-base-env/issues/313#issuecomment-7450819002)
- 会话读取缺少执行记录的应用与环境范围绑定。请 DeepSeek 核对 Agent Service 读取授权，保留同一项目的分页兼容。[#124 复现记录](https://github.com/layho/web-app-init-base-env/issues/124#issuecomment-7450849454)
- app-init 生成的点分 launchd 标签被双环境规划拒绝。请 app-init 和双环境负责人核对旧实例兼容、稳定的数据库标识与实际服务标签。[#307 复现记录](https://github.com/layho/web-app-init-base-env/issues/307#issuecomment-7450862585)

## 正式验收仍需补齐的证据

- A/B 使用授权的 macOS 验收账户和服务维护窗口，采集实际服务身份、回滚前后 checkout、运行及前端 SHA、数据库隔离、回执和健康。W09/W10 权限操作由宿主负责人执行。
- A/B 使用获准的通知测试目标及最小权限凭据取得真实外部投递与失败恢复证据；需要第二台独立获准宿主才能验收双机。降级状态和模拟发送均保留实际标记。
- UI 原件差异核对依赖获准提供的冻结设计原件。正式测试及部署继续以精确候选的 MacCI 回执和宿主运行证据为准。

## W07 工作包证据投影

在 macOS Chromium 以本地管理员测试账户登录隔离 Web，验证八项工作包在任务树显示“待合并”。原子更新测试快照并刷新后，同一批任务显示“已合并 · 待部署确认”，关联 PR、未知责任人和未结项状态继续保留。本机浏览器、工作包契约及通知 API 组合回归为 17 通过、1 个严格预期失败，前端类型检查与构建通过。测试使用独立 SQLite 与快照。

按 [#279 P0 Review](https://github.com/layho/web-app-init-base-env/issues/279#issuecomment-7451869350) 补真实 `pr_tracking.collect` → `unified_tasks` 的隔离回归。一个合并 PR 可显式关联多个 Issue；无关联任务保持独立，PR 提交者和测试状态不生成 Issue 负责人或领取时间。

在 #459 归档 `0f9f6b57dc01c06652c81e275f2e6eb569951a17` 复现同仓库 URL 在首次扫描关联到 313、复用精确 MacCI 成功的增量扫描却丢失关联。相同输入含跨仓库 URL，作用域必须在两条路径校验。临时归档验证两条路径传入仓库后，新增及已有测试 84 通过；生产模块由 [#459 原负责人](https://github.com/layho/web-app-init-base-env/pull/459#issuecomment-7452101145) 接手。当前正式 Preview 基线上的同仓库限定测试为严格预期失败，修复进入基线后撤掉标记。
