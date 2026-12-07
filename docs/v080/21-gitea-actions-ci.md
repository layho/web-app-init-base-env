# Gitea Actions 原生 CI 实机验证与 MacCI 替代方案

2026-12-07，Gitea 28.4.0（本机 127.0.0.1:3000）、gitea-runner 6.2.0（当时为 host 模式）。
验证仓库 `layho/v080-gitea-contract-test`，源码经 `preview-src`/`main-src` 分支注入，
全程可信回环、无 GitHub 外网依赖。

正式 Runner 后来取消了 host 标签。当前可信工作流 `.gitea/workflows/delivery-ci.yml` 仍使用预构建镜像 `v080/ci-deps:20261207-v2`。联网准备和回执回写跑在 `v080-ci-container`；全量测试跑在 `v080-ci-offline`，该 Runner 使用 Docker `--network none` 与 `--init`。工作流不解释候选 Dockerfile，也不安装网络拦截器。不要为了让旧的 `runs-on: host` 重新入队而恢复 host 标签。下面的表格只描述当次 host 模式验证。

## 实测结果（可复现）

| 项目 | 结果 |
|---|---|
| 精确候选 | head=`f8bea511cb78`（最新 preview）base=`1d76153b6996`（最新 main）merge=`88804512b71d` tree 已记录；断言 merge 双父（^1=base、^2=head）且互为祖先 |
| 全量后端 | 容器内 `--network none`：**1615 passed, 25 skipped, 4 xfailed, 127 subtests, 92.53s** |
| 前端构建 | 同一 CMD 内 `npm run build` 通过 |
| 失败/取消 | 失败分支 → failure；cancel API → 200；并发按 `maxParallel=1` 串行 |
| 状态/日志 | `/actions/tasks`、`runs/{id}`、`runs/{id}/jobs`、`jobs/{id}/logs`、`runs/{id}/logs`(zip)、`commits/{sha}/statuses` 全部可用 |
| 持久化 | 标准 LaunchAgent `com.layho.gitea-runner`（RunAtLoad+KeepAlive+PATH），`kill -9` 后 12s 内自动重启并重新 online；重注册后队列任务继续 |
| 精确一致性 | 镜像构建上下文来自 merge SHA 的 `git archive`，测试对象即合并树；最终合并产生的树与该 merge 树一致（内容等价） |

## 复用资产

- `deploy/gitea-actions/workflow-template.yml`：实测通过的完整工作流
- `deploy/gitea-actions/setup-runner.sh`：安装/注册/LaunchAgent 一键脚本
- `deploy/gitea-actions/actions_client.py`：只读状态/日志/SHA 状态查询客户端

关键点：
- 步骤必须 `set -euo pipefail`（无 pipefail 时 `| tail` 会把失败吞成成功，实测 run 9 假成功）
- LaunchAgent 必须显式配置 `PATH`（launchd 默认 PATH 无 `/usr/local/bin`，`docker` 会 exit 127）
- 当次 host 验证依赖 `--labels host`。该标签现已取消；联网准备和回执在 `v080-ci-container`，全量测试在 `v080-ci-offline`。不再挂载宿主 Docker socket。

## MacCI 替代方案（最小实施，不重设计）

1. **测试执行器**：工作流直接复用 `deploy/macci/runner.py` 的 Dockerfile 定义与
   `--network none --cap-drop ALL --no-new-privileges --pids-limit 256 --memory 3g --cpus 2`
   参数；源码从 forge 回环注入，镜像层缓存复用。替代范围：pytest 全量、compileall、前端构建。
2. **任务调度器**：保留现有来料（Issue/PR/回执）→ 由 Gitea `push`/`pull_request` 事件触发；
   精确候选由工作流内的 `git merge` 生成并断言双父。替代范围：MacCI 的 worker 轮询与
   候选构建调度；保留 PREVIEW-MERGE 协调器（自动合并/部署仍由现有服务执行）。
3. **部署状态回执**：`com.layho.macci-receipt-delivery` 只重试 Preview 部署状态
   `macmini/deployment-v1` 和部署失败任务。CI 测试状态由工作流 publish 作业写入
   `delivery-ci/exact-candidate`，该服务不再补发 `macmini/isolated-tests-v1` 或测试评论。
   旧执行器 `com.layho.macci` 已移出默认服务列表；plist 与运行代次保留作回滚。
   源码变更不切换已经加载的 LaunchAgent，已安装代次要等单独受审安装后才按新职责运行。
4. **暂不替代**：生产候选镜像的发布流水线、自动合并、发布回执与 host 校验。

## 已知限制

- Gitea 28.4.0 API 不暴露 rerun（仅 Web UI），需要时由人操作或重新 push。
- 不要把宿主 Docker socket 或宿主凭据目录挂进任务容器。普通开发任务和正式任务使用同一套不挂载 socket 的容器标签。
- brew services 的 `sh.brew.gitea-runner` 与手动 daemon 同身份会冲突（unregistered runner），
  统一使用标准 LaunchAgent。
