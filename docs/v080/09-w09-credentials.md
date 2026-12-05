# V0.8.0 W09-B · 凭据槽位与可信录入后端（P0 子交付二）

执行任务：#306 P0 子项（#279 第四/五轮冻结约束）。前置 W09-A（维护服务）提供受保护
传输与审计；本子交付为三类外部 GitHub PAT 的槽位存储、代次/CAS、消费者部署、验证、
停用与授权时迁移绑定。

## 1. 交付组件

| 组件 | 路径 | 说明 |
|---|---|---|
| 凭据保险库 | deploy/app-init/credentials.py | root 独占存储；元数据注册表 + 0600 秘密文件；绝不进候选可读数据库 |
| 守护进程动作 | maintenance.py `credential_status/store/verify/disable` | 复用 W09-A 的 peer 身份/策略/事务/审计；秘密值仅经本地 socket 单次传输，不进日志 |
| 槽位 | web_pat / forge_pat / macci_pat | 内部 token（controller/application/executor/macci_scoped）由 Agent 服务签发，仅状态投影 |

## 2. 冻结约束落实（本子交付范围）

- 存储：`/private/var/db/base-credentials`（0700），秘密文件 0600 按代次命名；注册表仅存
  摘要/代次/来源/验证状态/消费者绑定，不存明文。
- 代次与 CAS：`store` 要求 `expected_generation` 与当前代次一致（首次为 None 且代次必须为 0）；
  同摘要重复提交幂等返回 unchanged；激活对每个消费者原子替换 + 失败有界回滚（无旧代次时
  清除部分部署）；上一代次保留为 retiring，撤销后绝不复活（disable 后 store 拒绝）。
- 消费者绑定来自授权时注册表（authorize 时登记），请求不能指定/覆盖路径、属主或激活方式；
  支持 token_file/env_file 两种，atomic_replace 或固定命令 bounded_restart。
- 验证：`verify` 仅真实 GET api.github.com/user 探测；网络/HTTP 分类记录，不冒充写权限或
  scope 已验证；失败不触碰活动代次。
- 审计/防重放：与 W09-A 相同事务账本（UUID 主键原子拒绝重复）；拒绝与崩溃均审计；响应只含
  元数据。
- 迁移：现有 Web .env / MacCI token 文件 / Forge 共享 token 的实际导入与来源登记由 W16
  实机授权窗口执行（本子交付提供 `source` 字段与初始化绑定，不自动复制宽权限旧 PAT）。

## 3. 测试与验证

- tests/test_credentials.py 7 项：初始化/状态投影、首次代次与幂等、CAS 拒绝、消费者部署
  与失败回滚、二代替换、停用删除与禁止复活、注册表篡改拒绝、无凭据验证拒绝。
- tests/test_maintenance.py 经守护进程的 credential_store/status 往返（真实 socket、peer
  uid 落账）与组件配对拒绝矩阵。
- 全量 pytest 与 registry 守卫随 PR 记录；正式 MacCI 待队列。

## 4. 未验证项（如实登记）

- 可信网页录入端（独立 origin 的部署选择）与 W08 凭据 UI 属 W09-C/用户确认项，本子交付
  不新增公网端口/页面；
- 三类 PAT 的真实消费者路径绑定与旧值迁移在 W16 一次管理员授权中登记执行；
- `bounded_restart` 消费者重启命令固定登记机制在 W16 按宿主实际服务核对。
