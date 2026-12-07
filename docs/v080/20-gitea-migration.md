# Gitea 迁移基线（V0.8.0 P0，C4 实际迁移）

生成：2026-12-06。负责人：Codex 主责；DeepSeek 负责 Agent Service/凭据/app-init/运行时适配；Grok 负责 MacCI/协调器/发布器/页面。本文件只记录**实测证据**；未验证项明确标注。

## 1) 部署实例实测（本机，2026-12-06 15:4x）

| 项 | 实测结果 |
|---|---|
| 服务 | `com.layho.gitea` LaunchAgent 运行中（pid 73758，gitea web --work-path /Users/layho/gitea） |
| 版本 | **28.4.0**（`GET /api/v1/version`） |
| 本地 HTTP | `http://127.0.0.1:3000` UI 200、API 200（可信本地路径，不经 Clash） |
| 公网 | `https://git.layho.com` API 200（ROOT_URL 配置；仅对外展示与备份用途） |
| 配置 | DOMAIN=git.layho.com、HTTP_PORT=3000、SSH_LISTEN 0.0.0.0:2222、INSTALL_LOCK=true |
| 用户 | 仅 `layho`（admin，id=1） |
| 仓库 | `layho/web-app-init-base-env.git`（12-04 迁移准备镜像，preview=`e1f4b05` = 3022361 快照）；隔离测试仓 `layho/v080-gitea-contract-test` |
| 认证 | 本地 HTTP token 头认证 **可用**（clone/push 实测通过）；SSH 2222 已注册 ed25519 key，`ssh -T` 仍报 publickey（待排查 SSH 内置服务/用户 key 生效，暂用 HTTP token 路径） |
| 凭据 | 迁移期使用本机 Gitea admin token（0600 存储于 `~/.config/v080-gitea/token`，不输出、不入库、不扩权）；正式切换需集中确认后另建最小 scope token |

## 2) API 方言矩阵（隔离仓实测）

| 契约 | GitHub | Gitea 28.4.0 实测 | 适配动作 |
|---|---|---|---|
| 提交状态字段 | `state` | **`status`** | 回执读写映射 |
| PR 文件状态 | `modified` | **`changed`** | 文件范围校验需同时接受 |
| compare 返回 | `status/merge_base_commit` | **仅 `{total_commits, commits}`** | 祖先判定改用 commits/父图或本地 git |
| PR 合并 | `PUT /pulls/{n}/merge` + `merge_method` | **`POST /pulls/{n}/merge` + `{"Do":"merge"}`** | 合并客户端适配 |
| issue/评论/branch/repo/pull/statuses 读 | ✓ | ✓（同 v1 路径） | 基址+认证头即可 |
| 认证头 | `Authorization: Bearer` | `Authorization: token` | provider 认证头 |
| 限流 | 5000/h core | 本地无速率限制 | 预算/退避逻辑对本地路径可旁路 |
| 编号 | issues/PR 共享序列 | 同 | 无需映射（镜像后新编号） |

**实测记录**：issue 201、comment 201、PR 201（mergeable true）、status 201（`status=success`）、statuses 读 200、PR files（`status=changed`）、compare `{total_commits:1, commits:[...]}`、merge POST 后 `state=closed merged=true`。

## 3) 调用点清单与适配归属

| 调用点 | 位置 | 适配内容 | 归属 |
|---|---|---|---|
| 回执/状态 outbox | `deploy/macci/runner.py`（status POST/读） | `status` 字段、`changed` 文件状态、写入错误文案 | Grok |
| 协调器/发布器 | `deploy/macci/merge_preview.py`、`publish_main.py` | compare/merge/PR 列表方言 | Grok |
| Agent Service GitHub 访问 | `deploy/agent_service/github.py`、`release.py`、`budget.py` | 基址、认证头、限流旁路、状态字段 | **DeepSeek** |
| 验收回执 | `app/release_acceptance.py` | compare 方言、status 字段、issue 创建 | **DeepSeek** |
| 派生升级 | `deploy/app-init/upgrade_pr.py`、`upgrade_auto_merge.py`、`upgrade_scheduler.py` | SOURCE_URL、compare/merge/statuses 方言 | **DeepSeek** |
| app-init 初始化/推送 | `deploy/app-init/app_init.py` | 远端 URL、push 认证、Cloudflare 无关 | **DeepSeek** |
| 可信凭据 | `deploy/app-init/credentials.py` | **Gitea token 格式**（40 hex）与 verify 探针（`/user`） | **DeepSeek** |
| 反馈/任务同步 | `app/feedback*.py`、`app/development_tasks.py` | API 基址/认证头 | 共享（先做只读双跑） |
| 网络诊断/页面链接 | `app/network_center.py`、`frontend` | 探测目标与仓库链接 | Grok |

## 4) 迁移工具（dry-run/备份/校验/恢复）

已有：完整裸仓镜像（refs+历史）；隔离仓全流程（Issue→PR→status→merge）实测通过。
待补（Codex 主责、我配合）：Issue/PR/评论/标签/附件/LFS 导出导入；身份/编号映射表；历史验收与测试证据导出；在途 PR/分支/租约/outbox 快照；源/目标对账与单一权威写入端校验。

## 5) 切换清单与回滚点（草案，需集中确认）

1. 冻结：停止旧写入（GitHub 侧）→ 排空/对账在途操作（lease/outbox/PR）。
2. 对账：以最新精确源/目标 SHA 与 Issue/PR 编号逐项校验。
3. 切换：provider 配置指向 Gitea 本地路径（127.0.0.1:3000 / 2222），GitHub 保留只读历史与可配置单向代码备份。
4. 回滚点：切换前为每个服务保存 provider 配置快照 + 旧写入端只读副本；回滚 = 恢复配置 + 重新对账（不双写）。
5. 禁止：删除源仓库、强推、自动故障切换、双写。

## 6) 协作路径（外部 Agent/ChatGPT 访问 Gitea）

- GitHub connector 无法访问本地 Gitea；Gitea = 本机服务，外部只能经 `https://git.layho.com`（Cloudflare 隧道）访问。
- 协作最小路径（待接通验证）：为外部 Agent 建独立 Gitea 用户 + 最小 scope token（repo:issue/PR/comment 读写），仅限指定仓库；操作记录留存 #310/#313。

## Gitea 启用维护窗口

以下顺序只在已确认的停写窗口执行。旧端 GitHub 数据保留，配置切换由各现有可信入口完成。

1. 先完成隔离应用的真实 Agent 领取、PR、正式 MacCI、Preview 运行 SHA、业务验收和隔离 Main，保留精确候选四元组。部署链各端仍依赖 GitHub 时暂停切换，继续隔离验证。
2. 暂停源端自动领取、写回、合并和发布，确认运行任务暂停在已保存检查点。停写后重采 Active Issue/PR、源与目标 HEAD、任务身份映射及在途状态。保存应用配置、数据库和裸库备份及恢复验证。本窗口只转移日常需要的 refs；既有审批与测试回执保留原始身份和关联 SHA，旧回执不写入新 Forge 的正式状态。
3. 生成精确授权清单，仅列 Main、Preview 和同仓库在途分支。核对清单中的仓库、旧 ref、新 ref 和摘要。目标仓须保持无其他写入方，目标凭据只向本机 Gitea 回环提供。计划过期后重新生成，保持禁止强推和删除。

```sh
python -m scripts.forge_cutover plan SOURCE_BARE TARGET_BARE http://127.0.0.1:3000/OWNER/REPO.git NEW_PLAN_JSON refs/heads/main refs/heads/preview EXPLICIT_ACTIVE_REF
python -m scripts.forge_cutover apply SOURCE_BARE PLAN_JSON APPROVED_PLAN_SHA256 GITEA_TOKEN_FILE GITEA_ACCOUNT
```

脚本在干净临时裸库中拉取精确对象，先只读确认目标旧值，再让 Git 检查实际推送协商返回的旧值，通过一次普通原子推送更新所列 refs 并读回。返回 `already_applied` 表示目标已经等于计划。结果未知时保留清单并只读对账，禁止盲目重试。实机演练使用专用仓的两个临时分支，原子创建、重复执行与快进均通过。

导入当前任务使用 `python -m scripts.forge_active_import ACTIVE_PLAN_JSON APPROVED_PLAN_SHA256 GITEA_BINDING_JSON GITEA_TOKEN_FILE NEW_MAPPING_JSON`。清单含 `schema: 1`、源/目标仓 `source`/`target` 和 `items`。每项写明 `kind`（`issue` 或 `pull`）、原 `number`、`title`、`body`，PR 再提供 `head`/`base` 的 `ref`、`sha`。完成后输出来源到目标的实际编号映射。重新执行用相同计划和新的结果路径，工具复验已有记录，不重复创建。请求发出前会在计划旁写待决记录；远端结果未知且找不到唯一匹配标记时停止，保留待决记录。启用前仍需授权映射负责人、来源标签和正式回执，导入不会复制历史审批或把任务自动加入运行队列。

4. 通过已有安装/运行时配置接口切换 Agent、Web、MacCI、Preview 更新器和 Main 发布器，逐一核对可信接口和运行配置，再启用唯一 Gitea 调度写入端。用已映射任务实测登录、领取、真实回执和部署 SHA。此处需要 A/B 的实际配置契约和可信部署材料；ref 工具的成功只确认 Git refs。
5. 验证未通过时先暂停 Gitea 写入端并保存任何新工作。只有在新写入、在途 PR 及实际运行候选全部对账后，才用既有可信入口恢复旧配置和唯一源端调度。保留目标 refs 和历史，生产回滚不靠逆向改写 Git 历史。

## 7) 在途交付只读对账

```sh
python -m scripts.forge_runtime_audit AGENT_DB MACCI_DB MACCI_OUTBOX PREVIEW_JOURNAL REPO PROJECT preview
```

输入应为当前维护窗口内受控备份的私有独立 SQLite 快照、隔离的 MacCI outbox 副本，以及该仓专用的 Preview 日志库。遇到 SQLite sidecar、未知关键表或范围不匹配时退出 2。存在排队/租约任务、未确认事件或回执、交付槽、待投递状态或未决定的 Preview 推送时退出 1。退出 0 只表示四类快照中未观察到这些阻塞，需要通过已停写的源权威端和目标 ref 补核实际结果。MacCI 数据以仓库为粒度保守计入，不能当成用户环境级凭据授权。

输出仅供恢复和对账，包含候选四元组及投递方向，省略租约值、token、详细日志和业务正文。旧 journal 或 outbox 未提供 Tree 时记录为 `null`，不能用该部分记录满足正式测试门禁。工具不持有跨服务事务，也不代替暂停领取、清空队列、验收映射或 Main 的独立发布对账。

## 8) 附件字节归档与恢复

```sh
python -m scripts.forge_attachments backup SOURCE_MANIFEST DOWNLOADS NEW_ARCHIVE
python -m scripts.forge_attachments restore ARCHIVE NEW_RESTORE_DIR EXPECTED_MANIFEST_SHA256
```

清单为 `{"schema":1,"attachments":[{"id":"asset-18","origin":"owner/repo/issue/7/asset/18","size":36}]}`。按清单 ID 命名已下载的本地文件。可加入原始 `sha256`，供备份交叉核验。工具禁止从清单下载网址，必须通过已受信 forge 入口取证；避免在清单中放凭据或带签名链接。记录备份返回的清单 SHA-256，恢复时以其核验完整清单及每份附件。失败后使用新目录重试。

Gitea 28.4.0 专用仓 Issue #5 已通过原生 API 写入测试附件，再经受信回环下载 36 字节、归档及逐字节恢复。此证据覆盖隔离仓附件迁移；GitHub 历史 Issue/PR 内嵌附件完整盘点和生产目标读回仍待核验。
- 未接通前 GitHub 协作记录保留，任务不失联。
