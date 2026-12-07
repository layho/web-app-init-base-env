# Gitea Actions 原生 CI 实机验证与 MacCI 替代方案

2026-12-07，Gitea 28.4.0（本机 127.0.0.1:3000）、gitea-runner 6.2.0（host 模式）。
验证仓库 `layho/v080-gitea-contract-test`，源码经 `preview-src`/`main-src` 分支注入，
全程可信回环、无 GitHub 外网依赖。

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
- runner 使用 `--labels host` 才能在本机 Docker 上执行 `docker build/run`

## MacCI 替代方案（最小实施，不重设计）

1. **测试执行器**：工作流直接复用 `deploy/macci/runner.py` 的 Dockerfile 定义与
   `--network none --cap-drop ALL --no-new-privileges --pids-limit 256 --memory 3g --cpus 2`
   参数；源码从 forge 回环注入，镜像层缓存复用。替代范围：pytest 全量、compileall、前端构建。
2. **任务调度器**：保留现有来料（Issue/PR/回执）→ 由 Gitea `push`/`pull_request` 事件触发；
   精确候选由工作流内的 `git merge` 生成并断言双父。替代范围：MacCI 的 worker 轮询与
   候选构建调度；保留 PREVIEW-MERGE 协调器（自动合并/部署仍由现有服务执行）。
3. **回执发送器**：保留现有 receipt-delivery 服务与状态语义；Actions 状态作为独立 context
   （`<workflow> / <job> (<event>)`）通过 `commits/{sha}/statuses` 读取并接入现有页面，
   不与 MacCI 的 context 争用。
4. **暂不替代**：生产候选镜像的发布流水线、自动合并、发布回执与 host 校验。

## 已知限制

- Gitea 28.4.0 API 不暴露 rerun（仅 Web UI），需要时由人操作或重新 push。
- 宿主 Docker socket 是 host runner 的信任边界；Linux 下建议官方 act_runner 容器或 dind。
- brew services 的 `sh.brew.gitea-runner` 与手动 daemon 同身份会冲突（unregistered runner），
  统一使用标准 LaunchAgent。

## 正式仓可信工作流来源（2026-12-07）

- 可信来源 = 本仓默认分支的 `deploy/gitea-actions/workflow-template.yml`（本文件同分支合并后生效），正式仓安装路径 `.gitea/workflows/delivery-ci.yml`；`pull_request` 事件从**基线分支**读取工作流，PR 内容永不落地宿主。
- 模板摘要（当前）：`sha256:d81d9a5fd266d45646580cd6e64ff3537e42f851c33534eea6ff6edd337c0374`；
- Runner 安装脚本 `deploy/gitea-actions/setup-runner.sh`、读取客户端 `deploy/gitea-actions/actions_client.py` 同源。
- 执行隔离边界：宿主仅执行（a）可信基线代码的 `git` 与 `merge_refresh` 合成、（b）docker build/run；候选内容仅在 `--network none --cap-drop ALL --no-new-privileges --pids-limit 256 --memory 3g --cpus 2` 的容器内运行；凭据仅通过 secrets/`http.extraHeader` 注入，不入 URL/argv/log。
- 正式 Runner（layho/web-app-init-base-env）：ID 4、`v080-official-ci`、label `host`、online、UID 501 用户态 LaunchAgent `com.layho.gitea-runner-official`。
