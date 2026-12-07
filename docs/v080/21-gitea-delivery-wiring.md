# Gitea 正式交付接线核对

Gitea 28.4.0 隔离仓 `layho/v080-gitea-contract-test` 的 PR #8 是现有联调输入。读取接口经宿主回环访问，展示地址为 `git.layho.com`。使用隔离凭据与独立工作目录。

| 现有调用点 | Gitea 接线及验收边界 |
| --- | --- |
| `deploy/macci/runner.py` 的 `eligible`、`current_candidate`、`resolve_tested_merge` | 对已登记的 Gitea 仓使用 `ForgeProvider.gitea_pull_parents`，核对 PR 状态、非 Draft、仓库、目标分支及现时 Head/Base。Gitea 不提供这里所需的 GitHub merge ref；在现有干净测试仓取两条分支并核对 SHA，调用 `merge_refresh.deterministic_merge`。向现有测试上下文写入该对象的 Merge 和 Tree。仍由既有 MacCI 正式离线运行。 |
| `runner.py` 的 `status` 与正式结果持久化 | Gitea 写入 `POST /statuses/{sha}` 的字段为 `state`，读取 `GET /commits/{sha}/statuses` 的字段为 `status`。复用 `set_status_once` 和 `commit_statuses`，保留登记的仓库身份、回执主体以及精确四元组。回执投递失败保留已运行结果，重启后只核对并补送。同名 GitHub 回执及自定义测试 context 不可替代。 |
| `deploy/macci/merge_preview.py` 的 `bind_tested_commit`、`verify_candidate`、`request_preview_update` | 在同一受信 binding 重读两个 refs，复用同一合成函数，确认结果的 SHA、Tree 和有序父提交与正式回执匹配。原权限、事务、快进及 WatchPaths 路径继续生效。换版后读本机实际服务的运行 SHA 与健康状态。 |
| `app/release_acceptance.py`、`deploy/macci/publish_main.py` 的 `accepted`、`ref`、`evidence`、`publish_one` | 接 Gitea 的仓库/Issue/评论/分支/状态入口，并保留既有授权主体、实际 Preview、预期 Main、候选 Tree 和回执校验。验收引用绑定到 Gitea 实例和仓库；显式验证 Main baseline 漂移拒绝、回执丢失后只对账，验收后对隔离 Main 做普通快进及运行 SHA 核对。 |
| Preview/Main updater 及安装运行时 | Git fetch 与展示/API 绑定分开，在原服务身份和隔离数据库下检查完全相同的运行制品。MacCI 服务源码合并后还需核对实际激活代次。 |

## 可执行验收

在 Mac mini 开发仓根目录，使用既有项目虚拟环境运行。

```sh
TMPDIR=/private/tmp V080_GITEA_REAL_TEST=1 python -m pytest -q -s \
  tests/integration_v080/test_gitea_candidate_contract.py \
  tests/integration_v080/test_forge_provider_contract.py tests/test_platform_registry.py
TMPDIR=/private/tmp python -m pytest -q deploy/macci/test_runner.py \
  deploy/macci/test_merge_preview.py deploy/macci/test_publish_main.py \
  tests/test_agent_service.py tests/test_release_acceptance.py
```

第一条读取真实 Gitea PR #8、认证拉取，分别在 Runner 和协调器的干净裸仓重建，已得到 Head `66bb0282eba0d10b825b48e7aa18fa3604f15949`、Base `b8875f3a9195e0dad4ddb79fa3695ebb5fe336c7`、Merge `342bfaf7dc4cb2ce7f4032d6cf5d8bd0d250a8b2`、Tree `d0a3c71e39a6ce042034f52877a6878dee84f4ce`。这里没有投递正式回执或推进任何 refs。第二条是共享消费者接线后的关联回归；正式隔离验收另取实际 Runner 回执、Preview 运行 SHA、用户验收与隔离 Main 运行 SHA。

## 生产维护入口待接线项

一次维护窗口的 refs 与在途 Issue/PR 已有精确计划、写入、验证和幂等恢复入口。服务配置切换需复用已安装的受信绑定及代次激活流程。本机活动 MacCI 代次 `af66a5e1e662dddaa45cc2d81a60c28843056ed31e6029a44a489b44e91263c0` 的 Runner 和 Preview 协调器尚未接入 Gitea，现有 HostOps 动作也没有 forge 配置切换入口。取得适配后的运行时与确切配置入口前，维护窗口只可执行只读预检，不签发实际生产切换命令。

最终一键执行前保存源/目标 exact refs、可信配置及数据库备份。先暂停源端领取与写入、对账在途事务，待切换及验证完成后只启用 Gitea 写入。回滚先停 Gitea 写入，保留并核对已产生的新任务、PR 和 refs，再恢复已保存的旧配置和唯一调度。禁止双写、删除源或强推。
