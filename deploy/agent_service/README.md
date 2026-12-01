# 公共 Agent Service

Agent Service 独立于应用 Web，保存宿主资源配置、应用登记和来源投递状态。Core 仍负责项目业务任务及交付状态，MacCI 提供正式测试证据，HostOps 执行获准的宿主操作。当前可运行范围为本地注册、来源登记、GitHub Issue 增量读取及可靠投递。

## 身份及应用接入

首次隔离运行准备服务账户独占的 `0700` 状态目录和服务账户拥有的 socket 目录。控制凭据采用 `secrets.token_urlsafe(32)` 生成，只写入服务账户所有的 `0600` 文件。服务只保存凭据摘要。所有请求使用 Unix Socket 上的 HTTP，应用凭据绑定一个项目及环境。认证与权限校验和写入在同一个 SQLite 事务内执行。

启动示例中的目录、身份均为隔离环境配置。

```sh
python3 -m deploy.agent_service.server --state /private/tmp/base-agent-demo/state \
  --socket /private/tmp/base-agent-demo/service.sock --host test-host \
  --controller-token-file /private/tmp/base-agent-demo/controller-token
```

- 控制实例调用 `POST /v1/register` 登记 `project, environment, repository`，然后调用 `POST /v1/credential` 配置该应用授权。授权前不会发放应用凭据。授权凭据通过宿主的受控文件路径传递。
- app-init 找到公共 Socket 及目标仓库 `.git/agent-service-token` 后，自动提交实际安装元数据。仓库和环境与宿主登记一致才激活。当前旧安装默认使用 `standalone`。已明确标记的双环境使用实际 `preview` 或 `main`。接入失败保留手动流程。
- 控制实例通过 `POST /v1/source` 绑定 `project, environment, source, kind, location, scope`。GitHub 的 `scope` 为明确允许自动领取的标签。相同仓库与标签的来源只登记一次；预览和正式授权分别管理。明确关联的反馈镜像可用 `POST /v1/source/link` 在读取镜像前登记。
- 应用调用 `POST /v1/events` 投递 `source, event_id, external_id, payload`。同一 ID 同内容重试返回原任务及序号，内容冲突会拒绝。读取 `GET /v1/events`，在消费者完成持久写入后，以 `POST /v1/events/ack` 提交已消费的 `sequence`。重启后可读到未确认记录。消费端按该序号幂等处理。

GitHub poller 仅读取授权标签下仍开放的 Issue，不读取评论作为授权，无发出 GitHub 写操作的路径。成功完整读取后保存游标，异常保留原游标并去重补读。扫描公开仓库时可省略 GitHub 凭据。常驻服务支持 `--github-sources-file`，文件为服务 UID 所有的 `0600` JSON 数组。每项配置绝对路径 `app_token` 和可选 `github_token`，扫描默认间隔 60 秒，故障独立退避。

```sh
python3 -m deploy.agent_service.github --socket /private/tmp/base-agent-demo/service.sock \
  --application-token-file /private/tmp/base-agent-demo/app-token
```

## 宿主服务接线

`service/` 提供独立 macOS launchd 与 Linux systemd 服务定义。安装前先走现有 HostOps 可信维护流程，准备专用非管理员账户及服务组，核对批准版本、独立状态目录和 Socket 访问权限。应用仅需受控的 Socket 访问权限及自己的凭据，状态目录与控制凭据都不对应用开放。macOS 需将 plist 中的 `__HOST_ID__` 替换成可信宿主身份，Linux 在配置文件中注入 `BASE_AGENT_HOST_ID`。首次安装和更换运行代需要管理员授权。

当前服务定义可用于隔离环境验证。正式安装器、受控升级及回滚和任务所有权迁移仍待接入。仅启动公共服务不会启用正式开发调度。

## MacCI 正式回执直连契约

控制实例预先登记 Core 队首的精确候选（仓库、项目、环境、任务、PR、Head、Base、Merge、Tree），为可信 MacCI 进程发放独立项目/环境凭据。应用凭据只能读取及确认本应用回执，提交回执须使用 MacCI 凭据。旧候选的结果保留为历史，消费者仍须核对当前 Core 候选。

隔离验证时，可在 MacCI 私有目录建立 `0600` 的 `agent-service.json`，结构为 `{"owner/repo":{"socket":"/absolute/agent.sock","token_file":"/absolute/macci-token"}}`。配置涉及既有 Runner 仓库规则，启用项目必须先完成调度权交接。已配置项目仅测试 Agent Service 中排队的精确候选。其他项目继续按旧处理。测试结束先写 MacCI 本地持久结果，再同步公共服务及 GitHub。网络未知会保留原测试结果，续投时核对候选，无需重测；两个目的地各自确认。配置和部署新 Runner 走现有可信升级流程。

当前已在隔离进程验证上报、镜像失败重试和跨项目拒绝。正式宿主尚未启用此路由，Core 消费以及通过回执自动修复、部署仍待接线。
