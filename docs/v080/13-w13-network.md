# V0.8.0 W13-A · 网络管理中心后端（P0 子交付一）

执行任务：#310（必交 P0）。父计划 #279。子交付边界：真实探测矩阵、分类、历史与只读
API；独立一级导航与页面在 W06 设计系统就绪后由 W13 交付 UI；节点探测/选择/切换仍属
独立 Clash 自愈服务（用户确认复用，不重复开发）。

## 1. 交付组件

| 组件 | 路径 | 说明 |
|---|---|---|
| 网络中心后端 | app/network_center.py | 五目标真实探测（github-api/github-git/pypi/npm/base-origin），direct/proxy 双模式，8s 超时，状态分类（ok/tls/timeout/http/dns/refused/unknown），延迟；有界历史（≤200 条，原子写入）；只读，不改系统代理/TUN/DNS/Tunnel |
| Web API | app/main.py | GET /api/network/status（admin，no-store）；POST /api/network/retest（10s 限频） |
| 生成应用清单 | app_init.py FILES | 纳入 network_center.py；已审核哈希重钉 |

## 2. 边界与复用

- 代理地址复用 `github_budget.github_proxy_url()`（BASE_GITHUB_PROXY 默认 7897）；
  节点自愈与切换由既有 Clash 服务负责，本模块只报告状态与触发复测。
- 任何 HTTP 响应即连通（附状态码证据）；DNS/TLS/超时/拒绝分类到五类错误；
  探测输出不含凭据、响应体或代理内部信息。
- 历史仅存摘要（状态 per 目标 + 时间 + 代理开关），供趋势页使用；缺失标 unknown 不造数据。

## 3. 测试与验证

- tests/test_network_center.py 6 项：分类（http/超时/TLS）、历史有界持久、快照、
  无凭据断言；本机真实探测五目标全部 ok（evidence 随 PR）；全量 pytest 通过。
- 正式 MacCI 回执待队列；浏览器验证随 W13 UI 子交付执行。

## 4. 未在本子交付改变的边界

- US/JP 白名单与节点切换仍属既有独立 Clash 服务。本模块只探测本机监听端口，
  `operable` 恒为 false，没有外部控制器调用。
- 不修改系统代理、TUN、DNS、Tunnel 入站或生产路由。

## 5. W13-C · 后台快照与只读复测（B1）

- GET /api/network/status 只读最近一次快照、注册表、队列、告警和禁用原因；不探测。
- POST /api/network/retest 入队，接受时返回 202。无目标时做全量快照；带目标时只复测该目标与模式。
  操作者 10 秒冷却、队列上限 8。冷却期内不把已排队的延迟快照提前。冷却结束后，操作者全量快照会接管队列中的自动快照并带上 Git 直连，但不把一次性快照改成循环。正在执行的自动快照不会代替这次操作者请求。GitHub 直连必须显式 `diagnosis=true`，并且只读。自动循环快照保持 Git 走代理。
- 后台单线程消费队列，单次快照内本地探测最多 2 路。进程启动后按 300 秒重复快照；
  下一次在修复入队之前占位，队列满时仍保留这一项，探测失败也会重新预约。
  pytest 与 `NETWORK_CENTER_BACKGROUND=0` 不启动，离线测试不放网。
- 注册表覆盖 HTTP/消费者、依赖源、进程 UID、Docker、BuildKit、Tunnel、
  本机 Web/数据库、Clash 监听。Docker 与 BuildKit 只执行固定只读命令，缺失记为未配置。
  本机 Web 只连接本进程的 `--port`（否则 `BASE_PREVIEW_PORT`、`APP_ACCEPTANCE_PORT` 或 `PORT`），地址固定 127.0.0.1，不跟随代理。不知道端口时记为未配置，不猜测其他监听。
- 失败上下文自动复测最多 3 次。认证、限流、未配置和带 diagnosis 的直连不自动重试。
  单项复测只更新该目标，不改快照时间，也不写入历史。告警写入有界文件，通知渠道字段为 unknown。
- POST /api/network/rollback 只撤回尚未开始的操作者复测，不回滚网络配置。后台快照和自动复测不能撤回。
