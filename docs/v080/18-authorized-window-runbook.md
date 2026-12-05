# 授权操作窗口执行手册（真实 Mac mini 一次授权与验收）

用途：在用户明确给出的授权窗口内，把本地已验证、但需要 OS 权限/PAT/第二宿主的
项目一次执行完并留存证据。所有步骤失败即停，不跳过、不伪造回执。

## 0. 前置
- 宿主：Apple Silicon Mac mini（macOS）；管理员用户 layho（uid 501）。
- 代码：当前正式 main（或经批准的 preview 候选）干净检出；`.venv` 可用。
- 记录：每步命令、退出码、关键输出摘要、时间；写回 #279 检查点。

## 1. 一次授权（W09 #306）
1. 清理 sudo 缓存后重启（用户授权）：`sudo -k` → 重启 → 重新登录。
2. 以管理员身份执行受保护服务授权（非 sudo，由服务自身提权）：
   `python3 deploy/app-init/maintenance.py authorize --uid 501 --admin-uid 501`
   - 预期：stage→策略/状态根→LaunchDaemon bootstrap→health_check 全通过；
   - 记录：`launchctl print system/com.layho.base-maintenance`、`reconcile` 输出。
3. 跨 UID 调用验证：以 Preview 服务用户（_basepreview）与管理员各调一次 policy_status /
   credential_status；未授权 uid 必须被拒（审计账本记录 denial）。
4. 重启宿主机后再跑 step 2/3 的只读部分，确认策略与代次不漂移（reconcile drift=None）。

## 2. 三类 PAT 与内部 token（W09-B）
1. 录入（stdin-only）：`python3 deploy/app-init/trusted_entry.py store --slot web_pat --source runbook --expected-generation 0`（依次 forge_pat/macci_pat）。
2. 消费者生效：用真实 GitHub API 校验每类 PAT 的 scope 与实际调用（创建/读取/评论各一次，
   只读优先）；轮换：`store --expected-generation N` → 旧代次立即失效。
3. 内部 token：controller/application/executor/macci 由 agent 服务签发，验证各自 scope 拒绝跨域。
4. 禁用恢复：`disable --slot X --reason drill` → 消费者不可用 → 重新 store 恢复。

## 3. W10 双环境真实开通（#307）
1. 盘点：`python3 -c "from deploy.app_init import dual_environment as d; ..."`（inventory dry-run，读出阻塞项）。
2. 端口预留 → 工作区开通 → 数据库/角色创建（需宿主 Postgres 管理员授权，独立角色最小权限）。
3. 域名授权：仅在明确批准后经现有 Cloudflare 控制面变更 pre- 映射。
4. 备份/恢复演练：backup → 篡改 → restore → 校验（对应 environment_backup/restore）。
5. 失败中断：任一步失败即停止并记录补偿动作，旧环境保持可用。

## 4. 真实渠道投递（W11/W12）
1. SMTP/企业微信/Webhook 各录入凭据 → `test_send`（限频 5s）→ 实际收到后 verified 才置位。
2. 事件投递：触发一次真实通知事件，核对 outbox 状态 delivered、无重复投递。
3. 撤权验证：disable 渠道后发送被跳过并记录原因。

## 5. 第二宿主围栏与双机验收（W15 #312）
1. 第二台授权 Mac 注册：controller 调用 hosts register（能力证据）。
2. 所有权转移：hosts transfer → 旧宿主已领取执行的心跳/完成被拒（fenced/代次）。
3. 转移回：旧租约仍不可复活；断连恢复按既有接管规则。

## 6. W16 真实功能验收（#313）
1. Preview 真实浏览器：登录/反馈/任务/更新记录/设置/通知中心/网络管理/会话历史。
2. 三视口/深色/减少动态/键盘/零控制台错误；任务 SHA 与 API 一致。
3. 用户确认后按既有验收机制提交，Main 依真实验收推进；不自动发布。

## 结论记录
- 每步通过/失败、证据链接、剩余阻塞写回 #279 与 #313；未通过项不得勾选。
