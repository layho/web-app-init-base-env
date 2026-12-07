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
