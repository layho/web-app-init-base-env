# Gitea 现有仓库切换签发记录

2026-12-07 只读核对现有仓 `layho/web-app-init-base-env`，Gitea repo ID 2，默认分支 main，Actions 设置已启用。继续复用现有仓库、配置和历史；按有效任务范围补齐增量。

| 项目 | 核对结果 |
| --- | --- |
| Git 分支 | GitHub 306、Gitea 176，174 同名同 SHA，Main 和 Preview 两条同名分支均可快进。另 130 条源端独有分支只选与本轮开放开发有关的分支 |
| Main | `3022361404356833e5b6c8920feaa9491029d67a` → `88a90fb7d6ee3efeec22b6ad6f7b82852fa47268` |
| Preview | `e1f4b053c3ae0dd9fb0ef663bde33193a5899d92` → `26f1f7828faf336be6fca4e3ef0517939827ad3f`，现有 Preview 前后端运行后者 |
| Git 标签 | 两端均为 0 |
| Gitea 元数据 | all-state API 显示 Issue、PR、标签、里程碑、Release 均为 0；另有 161 条历史 `refs/pull/*`，含 `refs/pull/1/head` |
| 有效迁移范围 | 23 个开放 Issue、12 个开放 PR、14 个选定 refs（两个目标分支与 12 个缺失开发分支）；#496 堆叠 PR 暂缓创建，保留分支。源端有 11 个 Issue 标签 |

正式窗口以新版两端快照生成仅含缺失对象的清单。同名同 SHA 分支跳过，关联标签按名称去重。创建 PR 前须备份并确认新 Gitea PR 编号不会覆盖已有 `refs/pull/*`，出现冲突保留原引用及关联并暂停该项。GitHub 源和既有 Gitea 仓均保留。预采集文件在私有目录 `.v080-lead/gitea-cutover-20261207`。

| 预采集校验 | SHA-256 |
| --- | --- |
| `reconcile.json` | `fa0d3ff2227a6dfe2de79438cfe96406bca07dcf664afd5b09ae020c2ad67cad` |
| `inventory/refs.json` | `390d75165f5d7745cd058c21e5b5d229603ac31cd06524da182e7d2dc47a2378` |
| `inventory/active.json` | `ff0d0bfb9a0049e421d03eb195099aac029e4a07d76b3dcc0b8f16b2ddcdd085` |
| `inventory/relations.json` | `ef66d68820e1bb309f3e7fea518ce14ed4099b4de3efe3640ab8699360717e92` |
| `manifest.inventory.json` | `4b7769b6ca5aaeaf141c5ffde52a0b761fb580226f592d6b228f9981eea88325` |

## 运行时、凭据和工作流

- #485 已合并至 `011bfae1db5e7972b228b9a1183df3c96fcb453a`。Agent 活动代次 `5293f7641d18106c737d0b810e9a18dbb1889b6e626ed7e3c013764d644a5542` 与基线 `26f1f7828faf336be6fca4e3ef0517939827ad3f` 的实算 Agent artifact 一致。复用当前代次，待核对生产项目与轮询器的 Gitea 凭据引用及实际生效。
- 正式 Runner `v080-official-ci` ID 4、online/idle；标签 `[{"id":0,"name":"host","type":"custom"}]`，隔离仓为另一个 ID 3。生产 Runner 进程 UID 501 与 Gitea 服务和 MacCI 一致，须确认正式工作流受保护来源及执行隔离。当前正式 Preview 没有 `.gitea/workflows/delivery-ci.yml`，隔离 run 25 的固定摘要不作为正式批准。
- #499 源码精确提交 `734b824ace1123bb981e9be5f5dbe8a07cfa661e`。已有 104 passed、1 skipped、11 subtests；另在独立干净完整检出跑固定安装器 `--check` 成功。当前活动 MacCI 仍为 `af66a5e1e662dddaa45cc2d81a60c28843056ed31e6029a44a489b44e91263c0`。现有安装器仅识别三件套；以下两个 helper 在活动代次及旁路目录均缺失，发布器也需可信升级。三件套理论摘要 `2b8ecfab5bc98147e10797e5c90afcacb0f387344bd980bcb33bf0e689698b99` 仅用于核对，不单独激活。现役 updater 的 `preview_exact_target` 仍拒绝 Gitea origin，待交接正式制品。
- Web/Agent 的正式绑定为 `APP_FORGE_PROVIDER=gitea`、`APP_FORGE_BASE_URL=http://127.0.0.1:3000/api/v1`、`APP_ACTIONS_REPOSITORY=layho/web-app-init-base-env`。回环负责宿主访问，公网展示链接使用 `https://git.layho.com`。协调器配置为 `MACCI_FORGE_API=http://127.0.0.1:3000`、`MACCI_ISOLATED_REPO=layho/web-app-init-base-env`，无隔离分支覆盖。私有目录已保存协调器 plist 和 Git origin 的候选配置及 before/after 摘要。Web、Agent、协调器及迁移操作员通过各自既有的保护路径提供授权，正式 Web 配置和凭据核验仍待完成。

| #499 制品 | 实算 SHA-256 |
| --- | --- |
| runner.py | `575c1a855d7a1532ad55c024e8178fe76cf20d9cc81f486255d513f62dc31c16` |
| merge_preview.py | `3bc1213b1729a09427b72a96933c179a1a7a1047c8af1393db870eef82e883a2` |
| preview_journal.py | `d362b2c53917f5184b20e6bea78a82eaa14306c0bfc7c7379ab244b7afc43434` |
| publish_main.py | `84efc661fb00a97b8414130caa3dfd44b3e9a42940a4758c1ab941eb048a0c98` |
| merge_refresh.py | `1b834092f3e8ba03bd2cf4dfd83898a0363e0be78f8a904052a16eeece091c6a` |
| github_read_cache.py | `4558da0a50c5b725c5d753cd117d764d161053b80cb036977f2939eb6b1c113e` |

## 一次授权窗口

1. 固定 #500 交付候选、生产工作流、Runner、完整运行制品和独立凭据。说明受影响的 GitHub 写端、共享槽位和作业，备份现有 Gitea 仓 Git 数据、服务配置及数据库恢复点。
2. 受控停写及排空后重取快照，签发缺失有效对象、快进 refs、PR 引用、关联标签和编号映射，准备 root 专有的保护包和 manifest。
3. 在窗口内通过既有可信入口激活完整运行制品，再用下面的一条命令切换，核对实际 Preview SHA、健康和唯一调度。回滚按同一摘要执行，已有目标写入时先对账。Main 保持现有验收和授权。

```sh
sudo /usr/bin/python3 -I /private/etc/basepreview/gitea-cutover/activate_gitea.py apply APPROVED_MANIFEST_SHA256
```

脚本固定 SHA-256 `7d17f045b286d3cd55ebc67cdceb52d85038a027b4e9ea4dc8448f9ee07e952a`。正式 manifest 仍待封包，以上参数为命令格式。用同一批准摘要先 `check`、切换后 `verify`，恢复时 `rollback`，必要时附 `--reconciled-sha256 APPROVED_RECONCILIATION_SHA256`。完整字段与步骤见 [维护手册](22-gitea-enable-checklist.md)。
