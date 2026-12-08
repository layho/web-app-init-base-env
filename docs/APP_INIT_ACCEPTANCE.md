# App-init 测试与验收标准

验收以真实运行证据为准：真实运行 SHA、真实浏览器/HTTP 操作与授权主体。本机测试、计划输出、代码审查与 PR 均不能代替实际交付证据；缺环境时如实标记为“未验证”，不得伪造。

## 1. 本地自动测试

app-init 相关测试集中在 `tests/`，使用隔离环境执行：

```bash
python -m pytest -q tests/test_app_init.py tests/test_dual_environment.py tests/test_port_reservation.py tests/test_credentials.py tests/test_second_application.py tests/integration_v080/test_generated_app_contract.py
```

最小相关回归至少包含 `tests/test_app_init.py`（生成、预检、凭据、计划、冲突检测、Gitea 权限）。这些测试不需要真实仓库或宿主特权，可在隔离环境离线运行。

## 2. 计划模式验收

`--plan` 只读模式：

- 输出合法 JSON，含 repository/title/domain/preview_domain/install_directory/port/database/service/conflicts。
- Preview 域名等于 `pre-<正式域名>`；`pre-` 前缀域名被拒绝。
- 端口探测三态正确：`free`/`in-use`/`unknown`；`in-use` 为阻塞冲突，`unknown` 为非阻塞提示。
- 目录已被其他仓库占用时产生阻塞冲突；`--plan` 退出码为 1。
- 无阻塞冲突时退出码为 0。
- 计划模式不写入、不安装、不修改任何资源。

## 3. 宿主机预检验收

`--host-preflight` 输出 JSON，`checks_passed=true` 时退出码 0，否则退出码 2。预检是只读的，不安装、不启动服务；服务启动、端口预约、凭据、部署回滚与 CI 需单独验证。

## 4. 生成应用预检验收

`validate_generated_application` 在首次远程推送前必须通过：

- 必要文件存在（`app/main.py`、`requirements.txt`、`frontend/src/main.tsx`、`frontend/package.json`、`app/project_info.json`、`app/release_notes.json`）。
- 所有生成 Python 文件语法合法。
- 绝对导入（`app.*`、`app_modules.*`、`scripts.*`、`deploy.macci.*`、`deploy.macmini.*`）与相对导入可解析。
- 模板完整性失败时不得向远端推送初始提交。

## 5. 实机安装验收（需宿主授权窗口）

完整初始化在 macOS 宿主上必须逐项通过：

1. 服务实际启动：`.db`、`.web`、`.updater`、`.feedback` 运行，日志可读。
2. 运行 SHA：本机 `/api/version` 与公网返回均等于部署 SHA。
3. 数据库：`pg_isready` 通过，独立数据目录与 socket 目录权限正确。
4. 公网：HTTPS 登录、会话恢复、Cookie（Secure/HttpOnly）、CSRF、Origin 白名单通过。
5. 反馈：提交意见反馈后真实同步到 Issues 并产生编号。
6. 域名：DNS 解析与 Tunnel 回源指向本应用，不修改其他应用映射。
7. 升级：自动更新检查只读可用，手动更新使用同一交付机制。

## 6. 验收证据与禁止事项

- 证据必须包含真实运行 SHA、真实浏览器操作截图/日志与授权主体。
- 禁止用 launchd 已注册代替服务启动成功；禁止复用旧回执；禁止伪造回执与验收。
- MacCI 回执、实机能力与公网运行 SHA 缺环境时记为未验证，不用本机测试代替。
