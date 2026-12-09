import { Alert, Button, Card, Descriptions, Flex, List, Skeleton, Table, Tabs, Tag, Typography, theme } from 'antd'
import { ArrowDownOutlined } from '@ant-design/icons'

type ArchitectureLayer = { layer: string; technology: string; role: string }
type WorkflowStage = { title: string; description: string }
type LoopStage = { id: string; title: string; actor: string; cadence: string; description: string; mode: 'input' | 'automatic' | 'manual'; failure?: string }
type TaskModule = { module: string; scope: string; acceptance: string; issue: number }

type GuideStep = { title: string; detail: string; check?: string; caution?: string }
type GuideSection = { id: string; title: string; summary: string; steps: GuideStep[] }
type OperatingGuide = { scope: 'foundation' | 'application'; title: string; summary: string; cautions: string[]; sections: GuideSection[] }

function OperatingGuidePage({ guide }: { guide: OperatingGuide }) {
  return <Flex vertical gap="middle">
    <Alert type="info" showIcon message={guide.title} description={guide.summary} />
    {guide.cautions.map((warning, index) => <Alert key={index} type="warning" showIcon message={warning} />)}
    {guide.sections.map(section => <Card key={section.id} size="small" title={section.title}>
      <Typography.Paragraph type="secondary">{section.summary}</Typography.Paragraph>
      <List dataSource={section.steps} renderItem={(step, index) => <List.Item key={step.title}>
        <Flex vertical gap={6} style={{ width: '100%' }}>
          <Typography.Text strong>{index + 1}. {step.title}</Typography.Text>
          <Typography.Paragraph style={{ marginBottom: 0 }}>{step.detail}</Typography.Paragraph>
          {step.check && <Typography.Text type="secondary">验收依据：{step.check}</Typography.Text>}
          {step.caution && <Alert type="warning" showIcon message={step.caution} />}
        </Flex>
      </List.Item>} />
    </Card>)}
  </Flex>
}

type VersionRef = { version: string; sha: string }
type FoundationVersion = {
  repository: string
  role: 'foundation' | 'application'
  current: VersionRef | null
  latest: VersionRef | null
  checked_at: string | null
  stale: boolean
  attempted_at?: string | null
  source?: 'github_api' | 'gitea_api' | 'git_raw' | null
  error?: string | null
  status: 'unregistered' | 'unknown' | 'current' | 'different'
  auto_upgrade_enabled: boolean
  scheduler?: { registered: boolean; mode: 'create' | 'observe' | 'unregistered'; state: string; checked_at: string | null; stale: boolean; pr_url: string | null; target_sha: string | null; app_sha: string | null; review_count: number | null; blocked_files?: { path: string; action: 'conflict' | 'review'; reason?: string }[]; reason?: string | null; next_action?: string | null; last_success_at?: string | null; pending_target_sha?: string | null; repair_owner?: 'foundation' | 'application' | 'operator' | 'unknown' | null; repair_issue?: number | null; failure_module?: string | null; repair_exit?: string | null } | null
}

export type ProjectInfo = {
  foundation_version?: FoundationVersion
  repository_url?: string | null
  name: string
  summary: string
  architecture: ArchitectureLayer[]
  workflow: WorkflowStage[]
  development_loop?: LoopStage[]
  operating_guide?: OperatingGuide
  tasks: TaskModule[]
  refresh_status?: { state: string; task_id?: string }
}

function DevelopmentLoop({ stages }: { stages: LoopStage[] }) {
  const { token } = theme.useToken()
  return <Flex vertical gap="middle">
    <Alert type="info" showIcon message="基座开发与正式发布闭环"
      description="本图说明配置的工作机制，不代表各阶段实时执行成功。实际状态以开发任务、测试回执和运行 SHA 为准；当前自动测试是 Gitea Actions 精确候选。" />
    <Flex vertical align="center" style={{ width: '100%', maxWidth: 720, margin: '0 auto' }} gap={6}>
      {stages.map((stage, index) => <Flex key={stage.id} vertical align="center" gap={6} style={{ width: '100%' }}>
        <Card size="small" style={{ width: '100%', borderColor: stage.mode === 'manual' ? token.colorWarningBorder : token.colorBorderSecondary, background: stage.mode === 'manual' ? token.colorWarningBg : token.colorBgContainer }}>
          <Flex align="center" gap={10} wrap="wrap">
            <Typography.Text strong style={{ color: token.colorPrimary, fontVariantNumeric: 'tabular-nums' }}>{String(index + 1).padStart(2, '0')}</Typography.Text>
            <Typography.Text strong style={{ flex: '1 1 180px' }}>{stage.title}</Typography.Text>
            <Tag color={stage.mode === 'manual' ? 'gold' : stage.mode === 'input' ? 'default' : 'blue'} style={{ marginInlineEnd: 0 }}>{stage.actor}</Tag>
          </Flex>
          <Typography.Paragraph type="secondary" style={{ margin: '6px 0' }}>{stage.cadence}</Typography.Paragraph>
          <Typography.Paragraph style={{ marginBottom: stage.failure ? 8 : 0 }}>{stage.description}</Typography.Paragraph>
          {stage.failure && <Typography.Text type="secondary" style={{ display: 'block', borderTop: '1px solid ' + token.colorBorderSecondary, paddingTop: 8 }}>{stage.failure}</Typography.Text>}
        </Card>
        {index < stages.length - 1 && <ArrowDownOutlined aria-hidden="true" style={{ fontSize: 18, color: token.colorTextTertiary }} />}
      </Flex>)}
    </Flex>
    <Alert type="success" showIcon message="正式发布后继续收集意见反馈"
      description="未经验收的 preview 变更不得进入 main；后续需求回到第一步，下游应用独立升级。" />
  </Flex>
}

const schedulerLabels: Record<string, string> = {
  current: '已检查：基座一致', upgrade_pending: '升级 PR 待处理', draft_created: '升级 PR 已创建',
  upgrade_merged: '升级 PR 已合并，下一轮检查最新版本',
  upgrade_waiting_verification: '等待精确候选测试或安全校验，禁止合并',
  upgrade_review_required: '升级异常，需自动修复任务审查',
  upgrade_replaced: '过期候选已关闭，下一轮生成最新目标',
  upgrade_repair_linked: '已关联一个修复任务，测试通过后自动继续升级',
  upgrade_admitted: '升级候选已进入正式测试，等待精确候选回执',
  waiting_adoption: '观察模式，待兼容迁移', blocked: '升级受阻，需审查冲突',
  closed_pr: '关联 PR 已关闭', no_main: '应用 main 不可访问', error: '本轮调度检查失败',
  awaiting_first_check: '已登记，等待首次检查', unavailable: '调度器未登记',
}
const schedulerActions: Record<string, string> = {
  plan_latest_on_next_tick: '下一轮规划最新正式版本',
  wait_for_exact_candidate: '等待本候选的精确测试回执',
  wait_for_repair: '等待这一个修复任务；修复进入正式版本后自动继续升级，同一冲突不重复建任务',
  review: '停止自动处理；原因见具体原因，需要人工授权时不会覆盖文件',
  retry: '下一轮重试',
  none: '无需进一步自动动作',
}
const schedulerMode: Record<string, string> = { create: '自动创建升级 PR', observe: '仅观察（不会创建 PR）', unregistered: '未登记' }
const schedulerReasons: Record<string, string> = {
  host_identity_authorization_required: '宿主实例身份不能安全自动合并，需要人工授权，不会覆盖文件',
  host_script_conflict: 'manage.sh 未能按现有安全规则自动合并，不会覆盖应用身份',
  host_change_authorization_required: '宿主脚本或迁移需要人工授权，不会自动改写',
  deletion_authorization_required: '删除文件需要人工授权，不会自动删除',
  app_config_authorization_required: '应用专属配置需要人工授权，不会自动改写',
  manual_review_required: '该文件被标记为必须人工审查，不会自动改写或建重复任务',
  conflict_list_truncated: '冲突超过可完整分类的数量，未看到的文件可能需要人工授权，不会自动建任务或覆盖文件',
  public_file_conflict: '公共文件冲突已交给基座修复任务',
  application_owned_conflict: '应用业务文件冲突已交给应用修复任务',
  application_verifier_conflict: '应用验收脚本冲突已交给应用修复任务',
  mixed_file_conflict: '公共文件与应用文件同时冲突，已交给一个修复任务并写明各自责任',
  repair_closed_unresolved: '修复任务已关闭但冲突仍在，已停止重复建任务',
  repair_attempt_limit: '同一冲突达到重试上限，已停止重复建任务',
  repair_issue_ambiguous: '同一冲突发现多个修复任务，已停止再创建',
  conflict_unclassified: '冲突无法归类，已停止自动处理',
}

function safeRepository(value?: string | null) {
  if (!value) return undefined
  try {
    const parsed = new URL(value)
    const github = parsed.protocol === 'https:' && parsed.hostname === 'github.com'
    const local = parsed.protocol === 'http:' && (parsed.hostname === '127.0.0.1' || parsed.hostname === 'localhost')
    if ((!github && !local) || parsed.username || parsed.password) return undefined
    return parsed.pathname.split('/').filter(Boolean).length === 2 ? parsed.href.replace(/\/$/, '') : undefined
  } catch { return undefined }
}

export function FoundationVersionPanel({ info, loading, onRefresh, repositoryUrl, refreshState }: { info?: FoundationVersion; loading: boolean; onRefresh: () => void; repositoryUrl?: string | null; refreshState?: string }) {
  const renderVersion = (ref: VersionRef | null | undefined) => ref
    ? <Flex vertical gap={4}><Typography.Text strong>v{ref.version}</Typography.Text><Typography.Text copyable style={{ wordBreak: 'break-all' }}>{ref.sha}</Typography.Text></Flex>
    : <Typography.Text type="secondary">未登记或未取得</Typography.Text>
  const label = info?.role==='foundation' && info.status==='different' ? '基座验收环境与正式 Main 提交不同（正常候选迭代，不需要基座升级）' : info?.status === 'current' ? '基座已一致'
    : info?.status === 'different' ? '基座版本 / SHA 不同，待核对升级'
    : info?.status === 'unknown' ? '正式版本暂未核实' : '基座来源待登记'
  return <Flex vertical gap="middle">
    {refreshState === 'queued' || refreshState === 'running' ? <Alert type="info" showIcon message="版本状态正在后台刷新" description="继续显示最近一次成功结果；刷新完成后页面会自动更新。" /> : null}
    <Alert showIcon type={info?.status === 'current' ? 'success' : 'info'} message={label}
      description={info?.role==='foundation'?'当前运行的是基座验收环境；正式发布以 Main 实际提交为准，通过更新记录完成验收。' : '应用自身版本与基座版本独立。正式基座来源固定为 main，preview 不作为下游升级目标。'} />
    <Descriptions bordered column={1} size="small" items={[
      { key: 'source', label: '基座仓库', children: safeRepository(repositoryUrl)
        ? <Typography.Link href={safeRepository(repositoryUrl)} target="_blank" rel="noreferrer">{info?.repository || 'layho/web-app-init-base-env'}</Typography.Link>
        : <Typography.Text>{info?.repository || 'layho/web-app-init-base-env'}</Typography.Text> },
      { key: 'current', label: info?.role === 'foundation' ? '当前运行基座' : '当前应用基座', children: renderVersion(info?.current) },
      { key: 'latest', label: '最新正式基座', children: renderVersion(info?.latest) },
      { key: 'checked', label: '最近成功检查', children: info?.checked_at ? new Date(info.checked_at).toLocaleString() : '尚未取得' },
      { key: 'attempted', label: '最近尝试检查', children: info?.attempted_at ? new Date(info.attempted_at).toLocaleString() : '尚未尝试' },
      { key: 'query-source', label: '最近成功查询方式', children: info?.source === 'git_raw' ? 'Git main + 固定提交版本记录' : info?.source === 'gitea_api' ? 'Gitea API' : info?.source === 'github_api' ? '代码平台 API' : '尚未取得' },
      { key: 'auto', label: '自动升级模式', children: info?.scheduler ? schedulerMode[info.scheduler.mode] : info?.role === 'foundation' ? '不适用（基座本身）' : '调度器状态不可用' },
      ...(info?.scheduler ? [
        { key: 'scheduler-state', label: '调度器最近结果', children: schedulerLabels[info.scheduler.state] || '未知状态' },
        { key: 'scheduler-reason', label: '具体原因', children: info.scheduler.reason ? (schedulerReasons[info.scheduler.reason] || info.scheduler.reason) : '未记录' },
        { key: 'scheduler-next', label: '下一步', children: info.scheduler.next_action ? (schedulerActions[info.scheduler.next_action] || info.scheduler.next_action) : '未记录' },
        { key: 'scheduler-owner', label: '修复责任', children: info.scheduler.repair_owner === 'foundation' ? '基座仓库' : info.scheduler.repair_owner === 'application' ? '当前应用' : info.scheduler.repair_owner === 'operator' ? '需要人工授权' : info.scheduler.repair_owner === 'unknown' ? '尚未判定' : '未记录' },
        { key: 'scheduler-issue', label: '修复任务', children: info.scheduler.repair_issue ? String(info.scheduler.repair_issue) : '未关联' },
        { key: 'scheduler-module', label: '失败模块', children: info.scheduler.failure_module || '未记录' },
        { key: 'scheduler-exit', label: '精确候选退出码', children: info.scheduler.repair_exit || '未记录' },
        { key: 'scheduler-success', label: '最近成功升级', children: info.scheduler.last_success_at ? new Date(info.scheduler.last_success_at).toLocaleString() : '尚未成功' },
        { key: 'scheduler-pending', label: '当前处理候选', children: info.scheduler.pending_target_sha ? <Typography.Text copyable>{info.scheduler.pending_target_sha}</Typography.Text> : '无单独候选' },
        { key: 'blocked-files', label: '升级冲突文件',
          children: info.scheduler.blocked_files?.length
            ? info.scheduler.blocked_files.map(item => item.path + '（' + (item.action === 'conflict' ? '内容冲突' : '需要审查') + (item.reason ? '，' + (schedulerReasons[item.reason] || item.reason) : '') + '）').join('；')
            : '无已确认冲突文件清单' },
        { key: 'scheduler-checked', label: '调度器最近检查', children: info.scheduler.checked_at ? new Date(info.scheduler.checked_at).toLocaleString() : '尚未取得' },
        { key: 'scheduler-target', label: '调度器目标 SHA', children: info.scheduler.target_sha ? <Typography.Text copyable>{info.scheduler.target_sha}</Typography.Text> : '未取得' },
        { key: 'scheduler-pr', label: '升级 PR', children: info.scheduler.pr_url ? <Typography.Link href={info.scheduler.pr_url} target="_blank" rel="noopener noreferrer">{info.scheduler.pr_url.split('/').pop()} 号升级 PR（打开）</Typography.Link> : '当前无关联 PR' },
        ...(info.scheduler.review_count !== null ? [{ key: 'review-count', label: '冲突或待授权文件', children: info.scheduler.review_count }] : []),
      ] : []),
    ]} />
    {info?.scheduler?.registered && info.scheduler.stale && <Alert type="warning" showIcon message="调度器检查过期或尚未收到运行回执；不能确认自动升级正常运行。" />}
    {info?.stale && <Alert type="warning" showIcon message="未取得实时正式版本；已有数据仅供参考。"
      description={info.error ? info.error.split('/').map(e => (({ api_access_or_rate_limit: 'API 权限或访问限额', http_error: 'HTTP 请求失败', timeout: '查询超时', network_error: '网络连接失败', git_error: 'Git 查询失败', invalid_response: '版本响应无效' } as Record<string, string>)[e] || '查询异常')).join('；备用通道：') : undefined} />}
    <div><Button loading={loading} onClick={onRefresh}>刷新版本状态</Button></div>
    <Typography.Text type="secondary">自动检查缓存五分钟；手动刷新重新查询（最短间隔10秒）。调度器状态来自本机独立服务的只读回执，不等于精确候选测试或公网部署成功。升级仍须通过独立 PR、回归测试及验收。</Typography.Text>
  </Flex>
}

export function ProjectInfoPage({ data, loading, issueBase, onOpenTasks, onRefresh }: {
  data: ProjectInfo | null
  loading: boolean
  issueBase: string
  onOpenTasks: () => void
  onRefresh: () => void
}) {
  if (!data) return loading ? <Card><Skeleton active /></Card> : null

  return <Card title={data.name}>
    <Typography.Paragraph type="secondary">{data.summary}</Typography.Paragraph>
    <Tabs items={[
      {
        key: 'architecture',
        label: '架构设计',
        children: <Table
          rowKey="layer"
          size="small"
          pagination={false}
          scroll={{ x: 640 }}
          dataSource={data.architecture}
          columns={[
            { title: '层级', dataIndex: 'layer', width: 120 },
            { title: '技术', dataIndex: 'technology', width: 205 },
            { title: '职责', dataIndex: 'role' },
          ]}
        />,
      },
      {
        key: 'workflow',
        label: '开发流程',
        children: <List dataSource={data.workflow} renderItem={stage => (
          <List.Item key={stage.title}>
            <List.Item.Meta title={stage.title} description={stage.description} />
          </List.Item>
        )} />,
      },
      ...(data.operating_guide?.sections?.length ? [{
        key: 'operating-guide',
        label: '操作指南',
        children: <OperatingGuidePage guide={data.operating_guide} />,
      }] : []),
      ...(data.development_loop?.length ? [{
        key: 'development-loop',
        label: '开发闭环',
        children: <DevelopmentLoop stages={data.development_loop} />,
      }] : []),
      {
        key: 'foundation-version',
        label: '基座版本',
        children: <FoundationVersionPanel info={data.foundation_version} repositoryUrl={data.repository_url} loading={loading} onRefresh={onRefresh} refreshState={data.refresh_status?.state} />,
      },
      {
        key: 'breakdown',
        label: '任务拆解',
        children: <Flex vertical gap="middle">
          <div><Button onClick={onOpenTasks}>查看开发进度</Button></div>
          <Table
            rowKey="issue"
            size="small"
            pagination={false}
            scroll={{ x: 680 }}
            dataSource={data.tasks}
            columns={[
              {
                title: '模块', dataIndex: 'module', width: 170,
                render: (name: string, task: TaskModule) => (
                  <Typography.Link href={`${issueBase}/${task.issue}`} target="_blank" rel="noreferrer">{name}</Typography.Link>
                ),
              },
              { title: '交付范围', dataIndex: 'scope', width: 235 },
              { title: '验收条件', dataIndex: 'acceptance' },
            ]}
          />
        </Flex>,
      },
    ]} />
  </Card>
}
