# Gitea 正式启用维护窗口

## 取证与单命令准备

在独立开发仓执行。源裸镜像、目标裸仓及 GitHub 的开放 Issue/PR JSON 均须对应同一停写窗口。Issue JSON 需要 `number,title,body,author,labels`。PR JSON 需要 `number,title,body,headRefName,headRefOid,baseRefName,isCrossRepository,isDraft`。

```sh
python -m scripts.prepare_gitea_enable SOURCE_BARE TARGET_BARE OPEN_ISSUES_JSON OPEN_PULLS_JSON REVIEWED_WORKFLOW_SHA256 NEW_PRIVATE_PLAN_DIR
```

输出 `refs.json`、`active.json` 与 `relations.json` 及其 SHA-256。后者保留来源作者、标签和显式任务关联，供切换后复核编号。源仓外的关联不纳入本仓映射。分支移动、堆叠 PR、Draft 和缺失的工作流会留待处理。堆叠 PR 的已核对分支保留在 refs 计划中，避免导入时误改为已准备候选。退出 1 表示计划可审阅但存在上述阻塞，退出 2 表示输入或取证失败。退出 0 只说明这些资料通过核对。

## 已核对的边界

- 隔离 run 25 与 #497 验证 Actions 正式结果读取、隔离 Preview ref 和隔离 Main 发布。协调器日志明确未唤醒生产 updater。正式 Web 脚本的验收证据应分别包含实际后端运行 SHA、前端 build SHA、健康状态和更新日志。
- 正式 Gitea 仓 API 已显示 Actions 开启。Gitea 源 28.4.0 的隔离 run 25 工作流摘要已核对为 `bce1475edffec25958a04c1f0c6dcbc609af0b04f279773d88c5121cd2efe608`。当前正式源 Preview 尚无该路径。仓内 `workflow-template.yml` 是较早的实验模板，不能当成该摘要对应的配置。生产 Actions 运行前须确认独立 Runner 的授权分配和工作流的受信来源。
- #497 的 `isolated_drill` 只接受固定测试仓。活动代次仍未接生产 Actions receipt。正式 updater 的 `preview_exact_target` 还拒绝 Gitea origin。Grok 负责生产调度及真实运行目标的接线，DeepSeek 负责 Actions runner、凭据以及 Agent/Web 配置。现有配置入口尚未满足一次性激活和恢复要求，因此本文件未签发现网执行命令。
- 实查候选快照含 23 个开放 Issue、13 个开放 PR、15 个选定 refs。#496 的目标分支是另一条开发分支，须与依赖 PR 的实际落地顺序核对。正式切换前重取活跃数据，审批有效条目、身份、任务关联、租约和回执。

## 集中授权与执行顺序

1. 取得生产运行时制品的精确审核摘要、Actions 受信工作流及真实隔离 Web 更新证据。分别确认 Web/updater、Agent、Actions 和现有协调器使用何种用户、凭据引用、仓库、分支和服务。核对回滚用的配置及制品可以实际恢复。
2. 批准同一维护窗口中的停写范围、旧生产 Jobs、最小权限 Gitea 凭据、有效对象清单及验收标准。停止源端日常调度、合并与发布写入，保留历史和回执，并排空或记录待恢复操作。确认 Main 与其配置、数据库处于既有发布授权下。
3. 保存恢复校验通过的 Git 镜像、配置及数据库备份。重新生成上节三个计划，用现有 `forge_cutover apply` 和 `forge_active_import` 执行固定摘要的 refs 与开放记录迁移。只对账旧验收与测试记录。保持目标写入者唯一。
4. 通过已核实的可信激活入口切换配置与代次，逐个从运行进程验证目标绑定。保留 Gitea Actions 作唯一测试执行入口，保留必要的合并、部署、验证及回执组件。完成实时 Issue→任务→PR→精确 Actions→Preview 自动部署→验收。核对现有 Main 门禁，按独立授权发布。
5. 回滚时先暂停 Gitea 写端，保存延迟回执和新工作，精确对账在途 PR/分支和实际运行版本。随后恢复备份配置及原代次，再恢复唯一 GitHub 调度。GitHub 源数据不删除，远端 refs 不强推。无法证明目标已停止写入或有未知提交时保持暂停，先完成对账。

## 配置激活与回滚入口

`scripts/activate_gitea.py` 提供 `check`、`apply`、`verify` 和 `rollback`。先固定脚本 SHA-256，将核对过的副本及材料放到 root 专有的 `/private/etc/basepreview/gitea-cutover`，目录权限 0700、材料 0600。状态目录 `/private/var/db/base-maintenance/gitea-cutover` 同样由 root 持有，权限 0700。正式执行入口需要固定本次生产清单的 SHA-256。以下命令展示参数，签发时填入已核对的真实清单摘要。

```sh
sudo /usr/bin/python3 -I /private/etc/basepreview/gitea-cutover/activate_gitea.py apply APPROVED_MANIFEST_SHA256
```

同一入口换用 `check` 做切换前的只读服务检查，换用 `verify` 复查激活结果，两者共用维护锁。换用 `rollback` 恢复配置及原调度。切换日志由终端留存，包含具体阶段，凭据文件由各自用户权限保护。

### 清单结构及来源

| 字段 | 从何处取得 |
| --- | --- |
| `schema` | 固定为 1 |
| `target` | `http://127.0.0.1:3000/layho/web-app-init-base-env.git` |
| `main_sha`、`preview_sha` | 本次停写后的 GitHub 引用；Preview 的实际后端及前端必须已运行该 SHA |
| `previous_origin` | 旧 Preview 专用账户实际解析到的 GitHub origin |
| `workflow_sha256` | 正式 `.gitea/workflows/delivery-ci.yml` 原始文件摘要 |
| `actions_runners` | 正式仓专用 Runner 的完整名单，逐项为 `{"id":4,"labels":[...]}`；分别核对联网准备及断网测试的 ID 与完整 labels 数组 |
| `macci_generation`、`macci_modules`、`publisher_sha256`、`agent_generation` | 既有可信安装器确认的活动代次、三个 MacCI 模块摘要及单独发布器摘要 |
| `files` | 每个明确审批的配置键包含 `before`、`after` 两个 SHA-256；切换包中同名 `键.after` 存放完整新配置 |
| `transfer` | 干净迁移工具的绝对路径 `checkout`、`checkout_sha`、可信解释器绝对路径 `python`、裸镜像 `source`、`refs`、`active`、`binding`、`relations` 的路径及各自 `_sha256`、迁移专用 `token` 文件路径、Gitea `account`、映射输出的路径模板 `mapping_base` |

`files` 至少覆盖 `preview_env`、`preview_git` 和 `com.layho.delivery.preview-merge`。需要改动的 Agent 和 updater plist 一并列入。Web、Agent、协调器、迁移工具和 Actions 各自按已核对的用途引用凭据。切换包的 `gitea-operator-token` 用于正式仓 Actions 设置和专用 Runner 核验。任何令牌都留在本机保护路径。

脚本要求正式仓 Runner 名单与批准清单完全一致，且已批准的 Runner 均在线、未禁用。正式启用前由 Gitea 管理员确认工作流目录顺序、Runner 隔离、可调度来源及仓库写权限。所有此次导入的 PR 头须携带与正式 Preview 相同的已批准 Gitea 工作流。暂不符合条件的开发成果可按停写清单保留分支和源 PR 关联，待候选对齐后再开放 Gitea PR。停写后复核待迁任务及当前租约，明确仍保留在 GitHub 的记录，避免两套调度同时领取。

### 执行、故障与恢复

- `apply` 核验固定摘要和活动代次，持有四把 MacCI 工作锁排空受影响作业，检查 Agent 租约，再关闭目标仓 Actions。它调用现有迁移工具快进 refs、导入有效 Issue 和 PR，保留任务关联清单并核对生成映射的覆盖范围。映射路径和摘要保存在维护状态。
- 激活时按摘要备份原配置，原子替换签发的配置，以 Web 账户核对 origin 和精确 Preview ref，启动 Web 并核对实际后端、前端和健康。随后启用 Gitea Actions，按原注册范围恢复获准调度。旧 MacCI 测试执行器和 Main 发布协调器保持暂停。实际活动代次通过既有可信安装器部署，切换脚本会验证代次和摘要。
- Web 启动前的错误会按持久状态恢复原配置；保留已导入项目和未知操作记录供人工对账。脚本在新 Web 首次启动前持久化可能发生目标写入的状态，覆盖进程被中断的情况。超过这个边界后，回滚先关闭目标 Actions 并排空相关服务，再等待对账。将已审核的 `reconciled.json` 放在本次状态目录，内容为 `{"manifest":"APPROVED_MANIFEST_SHA256","gitea_writes_reconciled":true}`，使用 `rollback APPROVED_MANIFEST_SHA256 --reconciled-sha256 APPROVED_RECONCILIATION_SHA256`。若服务 checkout 已推进，须经原可信部署入口恢复并核对到清单的 Preview SHA，再恢复旧配置。
- 本地维护状态目录以批准清单摘要命名。发现现有状态时应读取状态及映射并按 `verify` 或 `rollback` 处理。由下一份重新取证并签发的清单重试。回滚保留 Gitea 上已写入的分支与项目记录，两端比对后处理，GitHub 历史及 Main 服务继续按原授权保留。

### 一次窗口的授权范围

1. 暂停基座 GitHub 写入及受影响的 launchd 调度，明确共享 Agent 执行器排空对其他应用的影响。确认所有外部写端和在途任务，并重取源清单。
2. 批准此次真正迁移的 refs、开放对象、任务关联与暂缓条目，以及目标仓保护、正式 Runner 和专用凭据。保存恢复验证过的配置、Git 镜像和数据库备份。
3. 通过既有可信入口安装已核对的 Agent、MacCI、发布器及 updater 制品。签核工作流、运行时、替换配置和本次清单摘要，再执行上面的一次性激活。
4. 核对 Gitea 单一调度及实际 Preview 运行证据，批准差异对账后的恢复边界。Main 发布走独立的现有验收授权。
