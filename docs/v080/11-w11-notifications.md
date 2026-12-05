# V0.8.0 W11-A · 公共通知核心（P0 子交付一）

执行任务：#308（落实 #276 1/2/4/5 首批）。前置 W02 已合并。
子交付边界：事件投影、订阅策略、去重合并、站内存储与只读 API；SMTP/企业微信/Webhook
等外部渠道与收件授权为 W12。

## 1. 交付组件

| 组件 | 路径 | 说明 |
|---|---|---|
| 通知核心 | deploy/agent_service/notifications.py | SCHEMA（订阅/消息/outbox）+ 事件表（17 类：任务领取/开发完成/Ready/MacCI 通过与失败/Preview 部署/待验收/验收拒绝/Main 发布/任务完成/额度耗尽与恢复/接管/异常与恢复/回执失败/无进展）+ 权威来源只读投影 + 去重合并 + 静默时段 + 订阅策略 |
| 服务接线 | server.py | schema 扩展注册；service 内 60s 通知投影线程（复用既有服务进程，不另建守护进程）；路由 GET /v1/notifications、POST read、GET/PUT subscriptions |
| 制品 | install.py FILES 纳入 notifications.py（防 D-002 类漏装），DIGEST/INSTALLER_DIGEST 重钉 | |

## 2. 契约要点

- 通知是业务状态只读投影：任何失败不阻塞交付、不重跑原任务；Web 状态仍为事实来源。
- 默认策略：重点即时事件（MAX_TITLES）默认开，任务领取等普通节点默认关，项目可按事件配置。
- 同根因合并：macci_failed 等以签名+窗口（900s）归并去重；不同 run/签名独立成条。
- 重启幂等：投影按唯一 dedupe_key 幂等，重复扫描不产生重复消息。
- 隔离：消息/订阅按 project+environment 严格隔离；mark_read 越界拒绝。
- outbox 表已就绪：W12 渠道适配器写入 channel/state/attempts，重试与失败不影响业务。

## 3. 测试与验证

- tests/test_notifications.py 6 项：真实事件投影、同根因窗口合并/窗口外新条、跨重启幂等、
  项目隔离、订阅与静默时段策略、越界拒绝；全量 pytest 1112 passed。
- 正式 MacCI 回执待队列；浏览器验证不适用（后端服务逻辑，W08 装配通知视图时做 UI 验证）。

## 4. 未验证项

- 外部渠道（W12）真实投递与失败重试矩阵；长时间无进展/异常恢复事件需与 W13 网络中心
  及 HostOps 心跳对账后接入；通知摘要（digest）合并策略为 W11 后续子交付。
