# API 同步与性能诊断

## 读取与同步

开发任务同步沿用 `scripts.sync_development_tasks`。后台 worker 获取 Gitea、Agent、Git 和部署证据后，将任务、PR、发布验收、版本、反馈 Issue 状态、Agent 能力、通知统计及部署状态写入 `logs/api-query-snapshot.json`。同一文件通过同目录临时文件和原子替换发布一个完整 generation；快照绑定 Forge 实例、仓库、运行环境和公开站点来源。

任务、更新记录、部署状态、项目版本、Agent 能力和通知统计 GET 只读取匹配当前环境的快照，不请求 Forge，也不启动 Git 子进程。Web 进程启动时将实际 SHA、版本和 PID 原子写入 `runtime-state.json`；后台 worker 以该运行标记为 SHA 来源，并在提交快照前再次核对，部署切换期间构建的旧 generation 会被丢弃。没有有效 Web 运行标记时，worker 不生成部署或验收投影。

快照为任务、PR、更新记录、部署、能力、通知、反馈 Issue 状态和版本分别记录 `state`、`stale`、`last_attempt_at`、`last_success_at` 及脱敏错误。某模块失败时继续保留其最近一次有效投影，其他模块仍按各自状态提供数据。部署后运行 SHA 不匹配会立即使更新记录、部署和版本投影过期，并由现有后台同步器重建；任务和 Agent 数据不会因此一并失效。对旧版未含模块状态的快照，读取时按已有投影自身的有效标记升级，超过 10 分钟则所有模块过期。过期更新记录的验收按钮保持关闭，写操作仍重新实时核验。

Gitea 本地 `merge-base` 缺少对象或执行失败时，后台尝试同一 Gitea 实例的 Compare API；仅明确的祖先/非祖先结果进入有界缓存。API 不确定或 Forge 不可用时继续返回最后有效记录并标记对应发布投影异常，不把不确定关系缓存为否。

任务页“刷新”通过 POST 排入已有后台同步 worker，返回任务标识和队列状态；重复请求合并。项目版本的手动刷新通过 POST 排入单飞后台刷新。验收、发布等写操作继续实时校验候选 SHA、精确测试和部署证据；缓存状态不授予发布权限。

## 诊断

API 响应提供 `X-Request-ID`、`Server-Timing` 和（有快照时）`X-Snapshot-Generation`。服务端在 `logs/api-performance.log` 轮转记录采样数据，包括路由、状态码、鉴权/数据库/文件耗时、Forge 请求数及耗时、Git 子进程数及耗时、聚合、锁等待和快照 generation。日志队列有界，满载时丢弃新诊断记录以免阻塞请求。日志不写认证凭据或请求体。

排查慢请求时，先从浏览器 Network 记录接口、状态码、TTFB 和 `X-Request-ID`，再按 request ID 查服务端诊断。对照同步 worker 的 `task-sync-status.json` 中阶段、请求数和耗时，区分页面读取与后台同步耗时。公网浏览器 TTFB 与 Mac mini 本地认证请求分开统计。

## 恢复与回滚

Forge 超时、拒绝或 Git 对象缺失时，GET 继续快速返回最后一次成功数据并标记过期；验收保持不可用。检查后台同步状态和本机 Gitea / Git 可达性，恢复后由现有同步任务补齐。不要删除快照、同步游标或缓存来伪造成功；如需回滚应用，沿用现有 Preview 更新器和发布回滚流程，并核对真实运行 SHA。

祖先关系缓存只保存已确定的 true/false，键含 Forge、仓库和完整 SHA；不确定结果不会缓存为 false。Gitea Compare 不返回 `status` 时，以正向与反向 `total_commits` 共同判定，单向计数或响应异常都保持 unknown。版本元数据只缓存成功解析并通过大小校验的完整 SHA。更换 Forge 实例或仓库会切换缓存身份。

## 验收数据

代码或 Gitea Actions 成功本身不代表性能验收完成。Mac mini 上应在同一硬件、数据集和运行 SHA 条件下，分别记录本地认证 API 的冷启动、至少 100 次热请求及 10 并发 P50/P95/P99 和错误率；公网 TTFB 单独报告。记录任务数量、Forge 地址类型、运行 SHA、候选 SHA、精确测试回执和制品摘要。

### 2026-12-11 Preview 部分实测

环境：Apple M4、16 GiB、macOS 15.6；本机直连 `127.0.0.1:18000`，Preview Gitea 地址为本机直连。运行 SHA 与前端 build SHA 均为 `51eb07b9d5c88d08cbff27be21801446db8a1da3`，Actions run #436 的候选 head 为 `f17dbfbc7da2db45129710b21dd44c261d0fe84d`。请求通过 HTTP，不经过公网代理。

| 路由 | 认证 | 样本 | P50 | P95 | P99 | 错误率 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `GET /api/version` 热请求 | 无需登录 | 100 | 3.570 ms | 4.624 ms | 7.325 ms | 0% |
| `GET /api/version`，10 并发 | 无需登录 | 100 | 29.226 ms | 57.887 ms | 62.024 ms | 0% |

单独观测的首个请求为 12.639 ms；Preview 已运行，不能视为冷启动数据。测量时 `/api/version` 的快照状态为 stale，错误为 `PublicationEvidenceUnknown`；实际运行 SHA 仍正确，手动更新能力保持关闭。该公开路由结果不代表受保护的 release-notes 或任务 API 达标。

用户整改前报告的 `release-notes` 为总耗时 8.42 s、TTFB 8.36 s、传输 49.56 ms。此前直接探测 Preview 受保护路由时没有认证会话，返回 401；该探测不能作为整改后数据或性能验收。Issue #512 的前后对照、公网浏览器 TTFB 和真实 Preview Network/页面证据仍待补录；剩余验收完成前，不标记为整体达标。

### 2026-12-11 隔离后端性能测量（非 Preview 实机数据）

环境：Apple Silicon Mac mini，容器内运行精确 Preview 源码 `9a8ce10d86e773687febe24281ff0434313c57bf`，独立 SQLite，Forge 调用 stub；通过本地登录页面建立认证会话。任务 API 使用 10,000 条合成投影记录。冷请求为每路由首次访问；热请求各 100 次顺序执行；并发为 10 组、每组 10 个并行请求。Chrome Fetch 计时包含响应 JSON 传输和解析。本数据衡量当前代码在隔离数据集上的行为，不代表真实 Preview 数据和宿主公网浏览器体验。

| 路由 | 冷请求 | 热 P50/P95/P99 | 10 并发 P50/P95/P99 | 错误率 |
| --- | ---: | ---: | ---: | ---: |
| `/api/version` | 95.8 ms | 0.9/1.4/4.0 ms | 4.2/8.7/11.0 ms | 0% |
| `/api/v1/development-tasks`（10,000 条） | 84.4 ms | 85.9/105.5/115.5 ms | 514.1/817.0/847.9 ms | 0% |
| `/api/release-notes` | 3.7 ms | 2.5/3.3/4.8 ms | 8.1/11.5/11.7 ms | 0% |
| `/api/v1/deploy/status` | 2.3 ms | 2.2/2.8/3.4 ms | 7.6/11.2/11.6 ms | 0% |
| `/api/hostops/v1/agent-pool/capabilities` | 2.6 ms | 2.2/2.8/3.0 ms | 7.9/21.9/25.0 ms | 0% |

任务路由顺序请求低于 200 ms，但 10,000 条完整响应在 10 并发下 P95 为 817 ms，未达到分页/并发性能验收要求；应继续改进大历史任务的按需分页，并验证父子任务关系、搜索和排序不丢数据。当前没有同条件的整改前受保护接口测量，也没有真实 Preview 认证会话；不得把本隔离结果当作前后对照或最终验收。

### 2026-12-12 任务聚合热点专项微基准（非 API 验收）

定位到 `unified_tasks()` 对每个 Issue 都重新解析所有 PR 的显式关联，输入 10,000 条任务和 100 条 PR 时，PR-Issue 关联解析量达到 1,000,000 次。将其改为构建一次 `Issue -> PRs` 索引后，使用 `v080/ci-deps:20261207-v2`、断网容器及相同合成输入重复运行 30 次：修改前中位数约 213.6 ms，修改后中位数 22.877 ms、P95 26.925 ms（约 89% 中位数改善）。这是后台投影聚合函数的微基准，不包含 Forge、快照发布、HTTP JSON 编码/传输，也不代表 10,000 条完整 API 响应性能；当前记录的完整 API 10 并发 P95 仍为 817 ms，分页/响应体优化及真实 Preview 同条件复测尚未完成。
