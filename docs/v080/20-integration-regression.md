# V0.8.0 长任务 C 集成回归

规格见 [#279](https://github.com/layho/web-app-init-base-env/issues/279#issuecomment-7450776846)。取样时 Main 为 `a6956662e9435da5d80ecc5996298d56a5ca5dbf`，集成测试基线为 Preview `5097d04a7e550cae27499ef40d7bcceb6e66b519`。历史实机交付证据见 [W16 验收记录](16-w16-acceptance.md)。本次回归未修改已有勾选，以下结果仅适用于本分支和记录中的测试环境。

| 任务 | 验证内容 | 边界 |
| --- | --- | --- |
| C0 累计验收 | 真实 Web 提交函数和发布器，临时 Git DAG 与裸仓库。核对精确候选、基线、50 项上限、功能去重、schema、并发幂等、基线变化替代，以及本地推送发生但回执未写入时的对账。 | GitHub API 由 fixture 提供。所有 ref 写入临时裸仓库。 |
| C1 macOS 更新与 Web | macOS 原生 Bash、Git 归档、实际 pytest 子进程、`env -i`、当前 UID、规范化临时路径和 Unix Socket。覆盖 setup ERROR、SIGTERM、空测试集、失败身份白名单、敏感输出不进入回执和临时日志清理。真实 curl 检查服务运行 SHA、前端构建 SHA、资源、健康及未登录边界。真实 Chromium 在隔离 Web 验证登录、刷新和再次打开更新记录。 | 健康门禁的故障 HTTP 响应由 loopback fixture 提供。关联回滚套件用实际 Git 和文件恢复，服务监管为 fixture。当前普通进程 UID，未切换受保护 launchd 服务。 |
| C2 会话与通知 | Unix Socket 上启动、停止和恢复真实 Agent Service，验证停机不可用、消息跨进程持久化、分页游标和已结束租约拒绝。两次独立通知进程共享临时 SQLite，验证结果未知持久化、凭据代次更新、重复入队去重和取消后不再投递。 | 通知发送端为模拟，未联系真实供应商。会话检测使用同一台宿主的隔离进程。 |
| C3 生成应用 | 真实 app-init 生成器、独立 SQLite、应用健康入口、Git 追踪的业务模块保持、真实监听端口占用与避让、生成元数据与双环境规划。 | 双环境生成契约当前预期失败。未开通数据库实例、域名或公网路由。 |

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
