# 迁移契约补录（来自 Issue 评论的用户授权与接口契约）

本文件把分散在 GitHub Issue 评论中、尚未入库的授权与契约固化到仓库，迁移后可不依赖 GitHub 链接。

## 管理员凭据数据库化（GitHub#306）

- 单管理员、固定槽位；保留现有账号与密码，不要求用户重设；
- 新增 `admin_users` 表/ORM/迁移（migrations/004_admin_users.sql，**已由 Owner 于 Preview 执行，不重复执行**）；
- 先只读诊断→幂等迁移→迁移后仅认数据库；已有行绝不覆盖；数据库故障显式失败，不回退 env/文件；
- 明文永不入库/日志/回执/Git；改密与撤销全部旧会话同一事务；
- 与 #463 回环登录串行交接；正式生产迁移需集中授权窗口；改密后禁止回滚到旧认证实现（旧实现会重读旧哈希）。
- 代码：`app/admin_credentials.py`（`APP_ADMIN_DB_AUTH=1` 开关，默认关闭）、`tests/test_admin_credentials.py`、`tests/test_admin_db_auth.py`。

## 公共 API 能力契约（GitHub#305 P1 Review）

| 能力 | 接口 | 约定 |
|---|---|---|
| 通知订阅 | `PUT /api/notifications/subscriptions` | event/enabled/quiet_start/quiet_end/digest/digest_hour；按项目隔离 |
| 渠道登记/编辑 | `PUT /api/notifications/channels` | channel/name/enabled/config；秘密不入 config |
| 渠道测试投递 | `POST /api/notifications/channels/test` | 受控投递，结果如实 |
| 会话消息 | `GET /api/sessions/messages?execution&after&limit` | 游标分页；不可用如实 available:false |
| 执行记录 | `GET /api/executions?limit` | 只读；失败如实 available:false |
| 凭据元数据 | `GET /api/v1/account/credentials` | 脱敏投影，秘密永不出本机工具 |

Agent 侧 PUT 分发与受限 body 读取、客户端 `allow_list`、数组响应与状态字段（Gitea `status`/GitHub `state`）均已适配并实测。

## 正式切换清单（GitHub#310）

1. 运行时：排空 executor → `install --digest <artifact> --host macmini-office --public-preview` → bootstrap/kickstart → 同步维护策略 `trusted_digests.agent-runtime` → health_check（agent_health=true）；
2. 配置（Web/updater/app-init 一次性写入）：`APP_FORGE_PROVIDER=gitea`、`APP_FORGE_BASE_URL=http://127.0.0.1:3000/api/v1`、`APP_FORGE_TOKEN`（0600/受保护注入）、`APP_ACTIONS_REPOSITORY`；
3. 凭据最小权限：Web=`read:repository+read:issue+write:issue`；Agent poll=`read:repository+read:issue`；app-init=一次性 `write:repository`；Actions=平台 `GITHUB_TOKEN`；管理员 token 保留不覆盖；
4. 回滚：先停 Gitea 写入口，恢复旧配置与唯一调度，保留并核对新产生的任务/PR/refs；不双写、不删源、不强推；
5. Main 发布保留独立授权与回执校验。

## 累计验收（GitHub#313 / #279）

- 验收记录含累计功能清单与证据；必须使用真实运行 SHA、真实浏览器操作与授权主体；
- 未完成操作闭环不得标完成；不可用能力必须显式 available:false 并给出原因，不造假。
