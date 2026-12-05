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

## 4. 未验证项

- Docker/OCI 与 OS 源探测、按应用/环境/执行身份的完整矩阵与人工介入（受控复测/审计）
  为 W13 后续子交付；US/JP 白名单与有界切换属既有 Clash 服务能力，本模块只展示其状态。
