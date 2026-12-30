import { useEffect, useRef, useState } from 'react'
import { RobotOutlined } from '@ant-design/icons'
import { Alert, Button, Card, Descriptions, Drawer, Empty, Form, Input, InputNumber, Modal, Select, Space, Switch, Table, Tag, Typography } from 'antd'
import { applicationAuthorizationStats, applicationDetailFacts, applicationRegisterChange, applicationRegisterFailure, applicationStatus, applicationStatusLabel, boundLifecycleFact, filterApplications, lifecycleSummaryFact, NOT_COLLECTED, type LifecycleFactBinding } from './application-list.ts'

type Environment = 'preview' | 'main' | 'standalone'
type Account = { id: string; concurrency: number }
type Agent = { id: string; vendor: string; account: string; model: string | null; effort: string | null; enabled: number; priority?: number;
  status?: string; unavailable_reason?: string | null; claim_allowed?: boolean; current_execution?: number | null; current_task?: string | null;
  current_task_title?: string | null; progress?: string | null; quota_retry_at?: number | null; quota_state?: string | null;
  quota_resets_at?: number | null; last_assignment_reason?: string | null }
type SchedulingPolicy = { parallel_enabled: number; max_parallel: number; quota_skip: number; auto_recover: number; reassign_on_recovery_failure: number }
type Application = { lifecycle?: {identity: Record<string, string>; registration_generation: number}; project: string; repository: string; environment: Environment; enrolled: number; suspended?: number }
type Grant = { project: string; environment: Environment; agent: string }
type Source = { id: string; kind: string; location: string; scope: string; enabled?: number; project?: string; environment?: Environment; since?: string | null; poll_interval_seconds?: number; next_trigger?: string }
type Audit = { at: string; project: string; environment: string; subject: string; action: string; detail: string }
type Pool = { concurrency: number; accounts: Account[]; agents: Agent[]; applications: Application[]; scheduling: SchedulingPolicy;
  grants: Grant[]; sources: Source[]; cooldowns: { account: string; until_epoch: number }[]; registration_audit?: Audit[] }
type TimelineEvent = { stage: string; timestamp: number; sequence?: number }
type Execution = { id: number; task: string; title?: string | null; progress?: string | null; progress_summary?: string | null; state: string; agent: string | null; session: string | null; reason: string | null; hold_reason?: string | null; heartbeat_at?: number | null; quota_retry_at?: number | null; quota_observed_at?: number | null; quota_windows?: {used_percent:number;window_minutes:number;resets_at:number}[]; timeline?: TimelineEvent[]; delivered?: boolean | number | null; checked_head?: string | null; generation?: number | null; recovery_count?: number | null; posture?: string | null; recovery?: boolean | null }
type Project = { project: string; repository: string; environment: Environment; sources: Source[]; executions: Execution[]; grants: Grant[];
  delivery: {merge: string; state: string} | null;
  logs: {sequence: number; execution: number; stage: string; timestamp: number}[] }
type ProjectAction = {action: 'accept' | 'run' | 'instruction' | 'control'; values: Record<string, unknown>}
type Change = { action: 'resources' | 'application' | 'authorization' | 'lifecycle_authorization' | 'source' | 'source_control' | 'application_control' | 'github_budget' | 'scheduling'; values: Record<string, unknown> }
export type LifecycleSummary = {project: string; environment: string; registration_generation: number; state: string; updated_at: string; code: string}
export type AgentPoolApi = {
  pool: (signal: AbortSignal) => Promise<Pool>
  save: (change: Change) => Promise<Pool>
  lifecycleSummary?: (project: string, environment: string, generation: number) => Promise<LifecycleSummary>
}
export type ApplicationAgentApi = {
  project: (signal: AbortSignal) => Promise<Project>
  act: (change: ProjectAction) => Promise<unknown>
}
const environments = ['preview', 'main', 'standalone'].map(value => ({value}))
const sourceKinds = ['gitea', 'github', 'feedback', 'custom'].map(value => ({value, label: {gitea:'Gitea', github:'Gitea（旧来源）', feedback:'反馈', custom:'自定义'}[value]}))
const protectedApplication = (row: {project: string; repository?: string}) =>
  row.project === 'base' || row.repository === 'layho/web-app-init-base-env' || row.project.toLowerCase().includes('panel')
const commandLabels: Record<string, string> = {
  capacity: '宿主并发', account: '账户额度', agent: '执行实例',
  application: '登记应用', authorization: '应用授权', source: '任务来源',
  github_budget: '接口凭据绑定', scheduling: '调度策略',
}
const states: Record<string, string> = {
  pending: '待领取', leased: '执行中', completed: '本轮执行结束', failed: '执行失败', stopped: '已停止',
}
const postureLabels: Record<string, string> = {
  waiting: '等待任务', developing: '正在开发', turn_finished: '本轮执行结束',
  waiting_commit: '等待提交', recovering: '自动恢复中', waiting_retry: '等待重试', blocked: '执行阻塞',
  stopped: '已停止',
}
function postureOf(row: Execution) {
  if (row.posture && postureLabels[row.posture]) return row.posture
  const reason = row.reason || ''
  if (row.state === 'leased') return 'developing'
  if (row.state === 'pending') {
    if (reason === 'provider_quota') return 'waiting_retry'
    if (reason === 'no_commit') return 'waiting_commit'
    if (row.recovery || reason === 'executor_interrupted' || reason === 'local_regression' || reason === 'no_evidence') return 'recovering'
    if (row.hold_reason) return 'blocked'
    return 'waiting'
  }
  if (row.state === 'failed') return 'blocked'
  if (row.state === 'stopped') return 'stopped'
  if (row.state === 'completed') return 'turn_finished'
  return 'waiting'
}
function postureText(row: Execution) {
  return postureLabels[postureOf(row)] || states[row.state] || row.state
}
function postureColor(row: Execution) {
  const posture = postureOf(row)
  if (posture === 'developing') return 'processing'
  if (posture === 'blocked') return 'error'
  if (posture === 'recovering' || posture === 'waiting_retry' || posture === 'waiting_commit') return 'warning'
  return 'default'
}
function ExecutionFacts({row}: {row: Execution}) {
  const next = row.quota_retry_at ? new Date(row.quota_retry_at * 1000).toLocaleString('zh-CN', {hour12: false}) : '未安排'
  const tree = row.checked_head ? '已检查提交 ' + row.checked_head.slice(0, 12) : '尚无检查提交'
  const reason = reasons[row.reason || ''] || row.reason || reasons[row.hold_reason || ''] || row.hold_reason || '无'
  return <Space direction="vertical" size={0}>
    <Typography.Text>本轮执行结束不等于开发交付完成。交付要看到提交、PR、精确候选回执和部署。</Typography.Text>
    <Typography.Text>工作树：{tree}</Typography.Text>
    <Typography.Text>恢复次数：{row.recovery_count ?? 0}{row.generation != null ? ' · 执行代次 ' + row.generation : ''}</Typography.Text>
    <Typography.Text>下次重试：{next}</Typography.Text>
    <Typography.Text>原因：{reason}</Typography.Text>
  </Space>
}
const reasons: Record<string, string> = {
  claimed: '执行已领取', session_opened: '会话已开启', local_checks_passed: '本地检查通过',
  completed: '执行结束', failed: '执行失败', instruction_queued: '网页指令已排队',
  operator_paused: '已请求暂停', operator_cancelled: '已请求取消', resumed: '已恢复排队', stopped: '已停止',
  provider_quota: '账户额度耗尽', executor_interrupted: '执行进程中断', local_regression: '联合回归未通过',
  priority_wait: '等待更高优先级实例', account_cooldown: '账户额度冷却', parallel_disabled: '并行执行已关闭',
  scheduler_parallel_limit: '已达并行任务上限', host_capacity: '宿主并发已满', account_capacity: '账户并发已满',
  agent_has_active_or_unfenced_execution: '实例已有执行中任务', workspace_guard_busy: '工作区围栏占用中',
  host_identity_required: '缺少宿主身份', fenced_to_other_host: '已围栏给其他宿主',
  reassigned: '任务已转派', session_restored: '原会话已恢复', dependency_wait: '等待前置任务',
  repair_queued: '已排队自动恢复', stop_loss: '同根因止损', stop_loss_same_root_cause: '同根因已停止自动恢复',
  conflict_wait: '等待无冲突的执行顺序', claim_conflict: '重复领取已拒绝',
  awaiting_claim: '等待执行实例领取', not_queued: '尚未进入领取队列',
}
const availability: Record<string, {color: string; text: string}> = {
  available: {color: 'success', text: '可用'}, busy: {color: 'processing', text: '执行中'},
  quota: {color: 'warning', text: '额度冷却'}, quota_unknown: {color: 'default', text: '额度未知'},
  unprovisioned: {color: 'default', text: '未签发凭据'}, capacity: {color: 'default', text: '并发已满'},
  disabled: {color: 'default', text: '已停用'},
}
function quotaWhen(row: Agent) {
  if (row.quota_state === 'exhausted' && (row.quota_resets_at || row.quota_retry_at)) {
    return '恢复于 ' + new Date((row.quota_resets_at || row.quota_retry_at || 0) * 1000).toLocaleString('zh-CN', {hour12: false})
  }
  if (row.quota_state === 'known' && row.quota_resets_at) {
    return '下次重置 ' + new Date(row.quota_resets_at * 1000).toLocaleString('zh-CN', {hour12: false})
  }
  if (row.quota_state === 'expired') return '额度记录已过期'
  return '未知'
}
function executionEvents(execution: Execution, logs: {sequence: number; execution: number; stage: string; timestamp: number}[]) {
  if (execution.timeline?.length) return execution.timeline.map((item, index) => ({...item, sequence: item.sequence ?? index + 1, execution: execution.id}))
  return logs.filter(item => item.execution === execution.id)
}

// This view only receives a project-scoped GET loader, never an action API.
export function AgentProjectStatus({load}: {load: ApplicationAgentApi['project']}) {
  const latest = useRef(load)
  latest.current = load
  const [snapshot, setSnapshot] = useState<{project: Project; receivedAt: number} | null>(null)
  const [failed, setFailed] = useState(false)
  const [selectedExecution,setSelectedExecution]=useState<number|null>(null)
  useEffect(() => {
    const controller = new AbortController()
    let timer: number | undefined
    const refresh = async () => {
      try {
        const project = await latest.current(controller.signal)
        if (!controller.signal.aborted) {
          setSnapshot({project, receivedAt: Date.now()})
          setFailed(false)
        }
      } catch {
        if (!controller.signal.aborted) {
          setSnapshot(null)
          setSelectedExecution(null)
          setFailed(true)
        }
      } finally {
        if (!controller.signal.aborted) timer = window.setTimeout(() => void refresh(), 5000)
      }
    }
    void refresh()
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [])
  if (!snapshot) return <Alert type={failed ? 'warning' : 'info'} showIcon
    message={failed ? '当前应用 Agent 状态读取失败' : '正在读取当前应用 Agent 状态'}
    description={failed ? '可能是服务离线、连接异常或权限变化；不会将未知状态显示为正常。系统会自动重试。' : undefined}/>
  const {project, receivedAt} = snapshot
  const current=project.executions.find(e=>e.id===selectedExecution)
  const grouped=new Map<string,Execution[]>()
  for(const e of project.executions){const key=e.agent??'未分配';grouped.set(key,[...(grouped.get(key)??[]),e])}
  const cards=[...grouped].map(([agent,executions])=>({agent,executions:[...executions].sort((a,b)=>Number(b.state==='leased')-Number(a.state==='leased')||b.id-a.id)}))
  return <div className="foundation-agent-overview"><Card title={project.project + ' · ' + project.environment} size="small">
    <Space direction="vertical" style={{width:'100%'}}>
      <Typography.Text type="secondary">最近成功读取：{new Date(receivedAt).toLocaleString('zh-CN', {hour12:false})} · 仅当前应用</Typography.Text>
      <Typography.Text>{project.repository}</Typography.Text>
      <Space wrap><Typography.Text type="secondary">已授权实例</Typography.Text>{project.grants?.length ? project.grants.map(grant => <Tag key={grant.agent} color={grant.agent === project.executions.find(execution => execution.state === 'leased')?.agent ? 'processing' : 'default'}>{grant.agent}</Tag>) : <Tag>未授权</Tag>}</Space>
      {project.delivery && <Space wrap><Tag>交付状态：{project.delivery.state}</Tag><Typography.Text code>{project.delivery.merge}</Typography.Text></Space>}
      <div className="foundation-agent-grid">{cards.map(({agent,executions})=>{const e=executions[0];return <Card key={agent} className="foundation-agent-card"><div className="foundation-agent-card-head"><span className="foundation-agent-symbol"><RobotOutlined/></span><strong>{agent}</strong><Tag color={postureColor(e)}>{postureText(e)}</Tag></div><div className="foundation-agent-meta"><span>任务 / 最近执行</span><strong title={e.task}>{e.title || e.task}</strong><span>Session</span><strong title={e.session??undefined}>{e.session??'未记录'}</strong><span>最近执行事件</span><strong>{project.logs.filter(l=>executions.some(run=>run.id===l.execution)).reduce((last,l)=>Math.max(last,l.timestamp),0) ? new Date(project.logs.filter(l=>executions.some(run=>run.id===l.execution)).reduce((last,l)=>Math.max(last,l.timestamp),0)*1000).toLocaleString('zh-CN',{hour12:false}) : '暂无记录'}</strong><span>最近心跳</span><strong>{e.heartbeat_at ? new Date(e.heartbeat_at*1000).toLocaleString('zh-CN',{hour12:false}) : '暂无心跳记录'}</strong><span>剩余额度</span><strong>{e.agent==='foundation-check'?'不适用':!e.quota_observed_at?'暂无额度记录':Date.now()-e.quota_observed_at*1000>600000?'额度记录已过期':e.quota_windows?.length?e.quota_windows.map(w=>(w.window_minutes===300?'5小时':w.window_minutes===10080?'7天':w.window_minutes+'分钟')+' '+(Math.round((100-w.used_percent)*10)/10)+'% · 恢复 '+new Date(w.resets_at*1000).toLocaleString('zh-CN',{hour12:false})).join('；'):'额度查询暂不可用'}{e.quota_retry_at && e.quota_retry_at*1000>Date.now() ? ' · 冷却至 '+new Date(e.quota_retry_at*1000).toLocaleString('zh-CN',{hour12:false}) : ''}</strong><span>执行记录</span><strong>{executions.length}</strong></div><Space wrap><Button size="small" onClick={()=>setSelectedExecution(e.id)}>会话与日志</Button></Space></Card>})}</div>
      {!cards.length&&<Empty description="当前应用暂无执行记录"/>}
    </Space>
  </Card><Drawer title="Agent 会话与执行事件" width="min(460px,100vw)" open={selectedExecution!==null} onClose={()=>setSelectedExecution(null)}>{current?<Space direction="vertical" size="middle" style={{width:'100%'}}><Typography.Text strong>{current.title || current.task}</Typography.Text><Typography.Text>执行 ID：{current.id}</Typography.Text><Typography.Text>Agent：{current.agent??'未分配'}</Typography.Text><Typography.Text copyable={Boolean(current.session)}>Session：{current.session??'未记录'}</Typography.Text><Tag color={postureColor(current)}>{postureText(current)}</Tag><ExecutionFacts row={current}/><Typography.Text type="secondary">仅展示当前应用实际执行事件，不等同于 CLI 完整日志。</Typography.Text>{current.progress_summary&&<Typography.Text>开发检查点：{current.progress_summary}</Typography.Text>}{(current.timeline?.length?current.timeline:project.logs.filter(l=>l.execution===current.id)).length?(current.timeline?.length?current.timeline:project.logs.filter(l=>l.execution===current.id)).map((l,index)=><Card key={(l.sequence??index)+'-'+l.timestamp} size="small"><Typography.Text>{reasons[l.stage]??l.stage}</Typography.Text><div><Typography.Text type="secondary">{new Date(l.timestamp*1000).toLocaleString('zh-CN',{hour12:false})}</Typography.Text></div></Card>):<Empty description="暂无本次执行事件"/>}</Space>:<Empty description="当前快照未包含该执行记录"/>}</Drawer></div>
}

export function AgentPool({api, section}: {api: AgentPoolApi | ApplicationAgentApi; section?: 'applications'}) {
  const latest = useRef(api)
  latest.current = api
  const [pool, setPool] = useState<Pool | null>(null)
  const [project, setProject] = useState<Project | null>(null)
  const [editor, setEditor] = useState<{command: string; values: Record<string, unknown>; locked: string[]} | null>(null)
  const command = editor?.command ?? ''
  const [notice, setNotice] = useState('')
  const writePending = useRef(false)
  const revision = useRef(0)
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const [acting, setActing] = useState(false)
  const [projectMessage, setProjectMessage] = useState('')
  const [instructionJob, setInstructionJob] = useState<Execution | null>(null)
  const [instruction, setInstruction] = useState('')
  const [instructionId, setInstructionId] = useState('')
  const [detailId, setDetailId] = useState<number | null>(null)
  const [dragAgent, setDragAgent] = useState('')
  const [loaded, setLoaded] = useState(false)
  const [applicationQuery, setApplicationQuery] = useState('')
  const [applicationStatusFilter, setApplicationStatusFilter] = useState<'all' | 'enrolled' | 'pending' | 'suspended'>('all')
  const [applicationDetail, setApplicationDetail] = useState<Application | null>(null)
  const [addOpen, setAddOpen] = useState(false)
  const [addError, setAddError] = useState('')
  const [lifecycleBound, setLifecycleBound] = useState<LifecycleFactBinding | null>(null)
  useEffect(() => {
    const stop = new AbortController()
    const refresh = () => {
      if (writePending.current) return
      const version = revision.current
      const fresh = () => !stop.signal.aborted && version === revision.current && !writePending.current
      const current = latest.current
      const pending = 'pool' in current
        ? current.pool(stop.signal).then(data => { if (fresh()) setPool(data) })
        : current.project(stop.signal).then(data => { if (fresh()) setProject(data) })
      void pending.catch(() => {
        if (fresh()) { setPool(null); setProject(null) }
      }).finally(() => { if (!stop.signal.aborted) setLoaded(true) })
    }
    refresh()
    const interval = window.setInterval(refresh, 5000)
    return () => { stop.abort(); window.clearInterval(interval) }
  }, [])

  function openEditor(command: string, values: Record<string, unknown> = {}, locked: string[] = []) {
    if (writePending.current) return
    setError(''); setNotice('')
    setEditor({command, values, locked})
  }

  async function save(values: Record<string, unknown>) {
    const current = latest.current
    if (!('save' in current) || !editor || !pool || writePending.current) return
    let change: Change
    if (command === 'agent') {
      change = {action: 'resources', values: {...values, model: values.model || null, effort: values.effort || null,
        enabled: values.enabled ?? true}}
    } else if (command === 'authorization') {
      const lifecycle = editor.values.lifecycle as Application['lifecycle']
      change = lifecycle
        ? {action: 'lifecycle_authorization', values: {...lifecycle, agent: values.agent, enabled: values.enabled ?? true}}
        : {action: command, values: {...values, enabled: values.enabled ?? true}}
    } else if (command === 'capacity' || command === 'account') {
      change = {action: 'resources', values}
    } else {
      change = {action: command === 'source' || command === 'github_budget' ? command : 'application', values}
    }
    setError(''); setNotice('')
    writePending.current = true
    revision.current++
    setSaving(true)
    try {
      setPool(await current.save(change))
      setNotice('配置已保存，资源池已重新读取。')
      setEditor(null)
    } catch {
      setError('Agent 配置未保存。请核对登记信息、权限和服务连接。')
    } finally {
      writePending.current = false
      setSaving(false)
    }
  }

  function submitControl(change: Change, success: string) {
    const current = latest.current
    if (!('save' in current) || writePending.current) return Promise.resolve()
    setError(''); setNotice('')
    writePending.current = true
    revision.current++
    setSaving(true)
    return current.save(change).then(data => {
      setPool(data)
      setNotice(success)
    }).catch(reason => {
      setError(reason instanceof Error ? reason.message : '操作未完成。请核对是否仍有执行中的任务。')
    }).finally(() => {
      writePending.current = false
      setSaving(false)
    })
  }

  function confirmControl(title: string, content: string, change: Change, success: string) {
    Modal.confirm({
      title, content, okText: title.startsWith('删除') ? '删除' : '确认', cancelText: '取消',
      okButtonProps: {danger: title.startsWith('删除')},
      onOk: () => submitControl(change, success),
    })
  }

  async function registerApplication(values: {project: string; environment: string; repository: string}) {
    const current = latest.current
    if (!('save' in current) || !pool || writePending.current) return
    const change = applicationRegisterChange(values)
    setAddError('')
    setNotice('')
    writePending.current = true
    revision.current++
    setSaving(true)
    try {
      const next = await current.save(change)
      setPool(next)
      const row = next.applications.find(item => item.project === change.values.project && item.environment === change.values.environment)
      setApplicationQuery('')
      setApplicationStatusFilter('all')
      setNotice(row && !row.enrolled
        ? `${change.values.project} 已写入授权列表，状态保持待登记。这次没有签发安装凭据，也没有启动初始化。`
        : '授权列表已更新。')
      setAddOpen(false)
    } catch (error) {
      setAddError(applicationRegisterFailure(error instanceof Error ? error.message : ''))
    } finally {
      writePending.current = false
      setSaving(false)
    }
  }

  async function act(change: ProjectAction) {
    const current = latest.current
    if (!('act' in current)) return
    setActing(true)
    setProjectMessage('')
    try {
      await current.act(change)
      setProject(await current.project(new AbortController().signal))
      setProjectMessage(change.action === 'accept' ? '验收已记录，正在发布。' :
        change.action === 'run' ? '已优先排队，等待可用实例。' :
        change.action === 'control' ? '操作已记录，请查看执行状态。' : '指令已排队，当前会话将在可用时继续。')
      if (change.action === 'instruction') {setInstruction(''); setInstructionJob(null)}
    } catch {
      setProjectMessage('操作未完成。请刷新后核对任务状态和权限。')
    } finally {
      setActing(false)
    }
  }

  function orderedAgents() {
    return [...(pool?.agents ?? [])].sort((a,b)=>(a.priority??0)-(b.priority??0)||a.id.localeCompare(b.id))
  }

  function savePriority(ordered: Agent[]) {
    void submitControl({action:'scheduling', values:{priorities: ordered.map((item, order)=>({agent: item.id, priority: order}))}}, '调度优先级已保存并立即生效。')
  }

  function movePriority(agent: string, direction: -1 | 1) {
    if (!pool || saving) return
    const ordered = orderedAgents()
    const index = ordered.findIndex(item=>item.id===agent)
    const target = index + direction
    if (index < 0 || target < 0 || target >= ordered.length) return
    const swapped = [...ordered]
    const current = swapped[index]
    swapped[index] = swapped[target]
    swapped[target] = current
    savePriority(swapped)
  }

  function dropPriority(source: string, target: string) {
    if (!pool || saving || !source || source === target) return
    const ordered = orderedAgents()
    const from = ordered.findIndex(item=>item.id===source)
    const to = ordered.findIndex(item=>item.id===target)
    if (from < 0 || to < 0) return
    const next = [...ordered]
    const [moved] = next.splice(from, 1)
    next.splice(to, 0, moved)
    savePriority(next)
  }

  const field = (name: string, label: string) =>
    <Form.Item name={name} label={label} rules={[{required: true}]}><Input disabled={editor?.locked.includes(name)} /></Form.Item>
  const scope = <>
    {field('project', '应用标识')}
    <Form.Item name="environment" label="环境" rules={[{required: true}]}><Select disabled={editor?.locked.includes('environment')} options={environments} /></Form.Item>
  </>
  const ranked = orderedAgents()
  const detail = project?.executions.find(item => item.id === detailId) ?? null
  const applicationRows = pool && section === 'applications'
    ? filterApplications(pool.applications, pool.grants, applicationQuery, applicationStatusFilter)
    : pool?.applications ?? []
  const authorizationStats = pool && section === 'applications'
    ? applicationAuthorizationStats(pool.applications)
    : null
  const liveDetail = section === 'applications' && pool && applicationDetail
    ? pool.applications.find(row => row.project === applicationDetail.project && row.environment === applicationDetail.environment) ?? null
    : null
  const detailFacts = liveDetail && pool ? applicationDetailFacts(liveDetail, pool.grants) : null
  const lifecycleGeneration = liveDetail?.lifecycle?.registration_generation
  const lifecycleFact = boundLifecycleFact(
    liveDetail && typeof lifecycleGeneration === 'number'
      ? {project: liveDetail.project, environment: liveDetail.environment, generation: lifecycleGeneration}
      : null,
    lifecycleBound,
  )
  useEffect(() => {
    const current = latest.current
    if (section !== 'applications' || !liveDetail || typeof lifecycleGeneration !== 'number' || !('lifecycleSummary' in current) || !current.lifecycleSummary) return
    const project = liveDetail.project
    const environment = liveDetail.environment
    const generation = lifecycleGeneration
    let active = true
    current.lifecycleSummary(project, environment, generation)
      .then(summary => {
        if (!active) return
        const matches = summary.project === project && summary.environment === environment && summary.registration_generation === generation
        setLifecycleBound({project, environment, generation, fact: matches ? lifecycleSummaryFact(summary) : '无记录'})
      })
      .catch(error => {
        if (!active) return
        setLifecycleBound({project, environment, generation, fact: lifecycleSummaryFact(null, error instanceof Error ? error.message : '')})
      })
    return () => { active = false }
  }, [section, liveDetail, lifecycleGeneration])
  return <Space direction="vertical" size="middle" style={{width: '100%'}}>
    {!pool && !project && loaded && <Alert type="info" message="当前实例尚未连接已授权的 Agent 服务" />}
    {notice && <Alert type="success" showIcon message={notice} closable onClose={()=>setNotice('')}/>}
    {error && <Alert type="error" showIcon message={error} closable onClose={()=>setError('')}/>}
    {pool && <>
      {section !== 'applications' && <>
      <Card title="宿主与账户并发" size="small" extra={<Button disabled={saving} onClick={()=>openEditor('capacity',{concurrency:pool.concurrency})}>调整宿主并发</Button>}>
        <Space wrap><Tag>宿主并发 {pool.concurrency}</Tag><Typography.Text type="secondary">账户与宿主并发共同限制任务执行数量。</Typography.Text></Space>
        <Table<Account> size="small" rowKey="id" scroll={{x:420}} dataSource={pool.accounts} pagination={false} columns={[
          {title:'账户',dataIndex:'id'}, {title:'最大并发',dataIndex:'concurrency'},
          {title:'额度冷却',render:(_,row)=>{const cooldown=pool.cooldowns.find(c=>c.account===row.id);return cooldown?<Tag color="warning">恢复于 {new Date(cooldown.until_epoch*1000).toLocaleString()}</Tag>:'未记录冷却'}},
          {title:'操作',render:(_,row)=><Button size="small" disabled={saving} onClick={()=>openEditor('account',{account:row.id,concurrency:row.concurrency},['account'])}>编辑</Button>},
        ]}/><Button type="dashed" disabled={saving} onClick={()=>openEditor('account')}>添加账户</Button>
      </Card>
      <Card title="调度策略" size="small">
        <Space direction="vertical" size="middle" style={{width: '100%'}}>
          <Space wrap>
            <Typography.Text>执行优先级：拖动行或上下移动。保存后无需重启，立即生效。</Typography.Text>
          </Space>
          <Table<Agent> size="small" rowKey="id" pagination={false} dataSource={ranked} onRow={row => ({
            draggable: !saving, onDragStart: () => setDragAgent(row.id),
            onDragOver: event => event.preventDefault(),
            onDrop: () => dropPriority(dragAgent, row.id),
          })} columns={[
            {title:'优先级', width:80, render:(_,row)=>{const index=ranked.findIndex(item=>item.id===row.id);return <Tag color={index===0?'processing':'default'}>{index+1}</Tag>}},
            {title:'实例', dataIndex:'id'},
            {title:'自动领取', dataIndex:'enabled', render:enabled=><Tag color={enabled?'success':'default'}>{enabled?'允许':'停用'}</Tag>},
            {title:'移动', width:150, render:(_,row)=><Space>
              <Button size="small" disabled={saving||ranked.findIndex(item=>item.id===row.id)===0} onClick={()=>movePriority(row.id,-1)}>上移</Button>
              <Button size="small" disabled={saving||ranked.findIndex(item=>item.id===row.id)===ranked.length-1} onClick={()=>movePriority(row.id,1)}>下移</Button>
            </Space>},
          ]}/>
          <Space wrap>
            <Space><Typography.Text>多 Agent 并行执行</Typography.Text><Switch checked={pool.scheduling.parallel_enabled===1} disabled={saving} onChange={checked=>void submitControl({action:'scheduling', values:{parallel_enabled:checked}}, '并行执行策略已保存。')}/></Space>
            <Space><Typography.Text>额度耗尽自动跳过</Typography.Text><Switch checked={pool.scheduling.quota_skip===1} disabled={saving} onChange={checked=>void submitControl({action:'scheduling', values:{quota_skip:checked}}, '额度跳过策略已保存。')}/></Space>
            <Space><Typography.Text>异常退出自动恢复</Typography.Text><Switch checked={pool.scheduling.auto_recover===1} disabled={saving} onChange={checked=>void submitControl({action:'scheduling', values:{auto_recover:checked}}, '异常恢复策略已保存。')}/></Space>
            <Space><Typography.Text>恢复失败自动转派</Typography.Text><Switch checked={pool.scheduling.reassign_on_recovery_failure===1} disabled={saving} onChange={checked=>void submitControl({action:'scheduling', values:{reassign_on_recovery_failure:checked}}, '转派策略已保存。')}/></Space>
            <Space><Typography.Text>最大并行任务数</Typography.Text><InputNumber key={pool.scheduling.max_parallel} min={1} max={256} precision={0} defaultValue={pool.scheduling.max_parallel} disabled={saving} onBlur={event=>{const value=Number(event.currentTarget.value);if(value&&value>=1&&value<=256&&value!==pool.scheduling.max_parallel)void submitControl({action:'scheduling', values:{max_parallel:value}}, '并行上限已保存。')}}/></Space>
          </Space>
        </Space>
      </Card>
      <Card title="Agent 实例" size="small" extra={<Button type="primary" disabled={saving} onClick={()=>openEditor('agent',{enabled:false})}>添加实例</Button>}>
        <Typography.Paragraph type="secondary">启用仅表示允许调度，不代表 CLI 已登录或模型可用。</Typography.Paragraph>
        <Table<Agent> size="small" rowKey="id" scroll={{x:1480}} dataSource={pool.agents} pagination={false} columns={[
          {title:'优先级', render:(_,row)=>{const index=ranked.findIndex(item=>item.id===row.id);return <Tag color={index===0?'processing':'default'}>{index+1}</Tag>}},
          {title:'实例',dataIndex:'id'},{title:'提供方',dataIndex:'vendor'},{title:'账户',dataIndex:'account'},
          {title:'模型',dataIndex:'model',render:value=>value||'默认'}, {title:'推理强度',dataIndex:'effort',render:value=>value||'默认'},
          {title:'自动领取',dataIndex:'enabled',render:enabled=><Tag color={enabled?'success':'default'}>{enabled?'允许':'停用'}</Tag>},
          {title:'当前可领取', dataIndex:'claim_allowed', render:value=><Tag color={value?'success':'default'}>{value?'允许':'不允许'}</Tag>},
          {title:'可用状态', render:(_,row)=>{const item=availability[row.status??'']??{color:'default', text:'已停用'};return <Space direction="vertical" size={0}><Tag color={item.color}>{item.text}</Tag>{row.unavailable_reason&&<Typography.Text type="secondary" style={{fontSize:12}}>{row.unavailable_reason}</Typography.Text>}</Space>}},
          {title:'当前任务', render:(_,row)=>row.current_task_title||row.current_task||'—'},
          {title:'进度', dataIndex:'progress', render:value=>reasons[value??'']??value??'—'},
          {title:'额度恢复', render:(_,row)=>quotaWhen(row)},
          {title:'最近分配原因', dataIndex:'last_assignment_reason', render:value=>reasons[value??'']??value??'—'},
          {title:'操作',render:(_,row)=>{const values={agent:row.id,vendor:row.vendor,account:row.account,model:row.model,effort:row.effort,enabled:Boolean(row.enabled)};return <Space wrap><Button size="small" disabled={saving} onClick={()=>openEditor('agent',values,['agent'])}>编辑</Button><Button size="small" disabled={saving} onClick={()=>openEditor('agent',{...values,enabled:!row.enabled},['agent'])}>{row.enabled?'停用':'启用'}</Button></Space>}},
        ]}/>
      </Card>
      </>}
      {section === 'applications' ? <Card title="应用列表" size="small" extra={<Button disabled={saving} autoInsertSpace={false} onClick={()=>{setAddError('');setAddOpen(true)}}>添加应用</Button>}>
        {authorizationStats && <Space wrap aria-label="应用统计" style={{marginBottom:12}}>
          <Typography.Text>总数 {authorizationStats.total}</Typography.Text>
          <Typography.Text>已登记 {authorizationStats.enrolled}</Typography.Text>
          <Typography.Text>待登记 {authorizationStats.pending}</Typography.Text>
          <Typography.Text>已停用 {authorizationStats.suspended}</Typography.Text>
          <Typography.Text>在线 {authorizationStats.online === null ? NOT_COLLECTED : authorizationStats.online}</Typography.Text>
          <Typography.Text type="secondary">只统计当前授权列表。在线没有证据时显示未采集。</Typography.Text>
        </Space>}
        <Space wrap style={{marginBottom:12}}>
          <Input allowClear aria-label="搜索应用" placeholder="搜索名称、仓库或授权实例" value={applicationQuery} onChange={event=>setApplicationQuery(event.target.value)} style={{width:280}}/>
          <Select aria-label="应用状态" value={applicationStatusFilter} onChange={setApplicationStatusFilter} style={{width:140}} options={[
            {value:'all', label:'全部状态'},
            {value:'enrolled', label:'已登记'},
            {value:'pending', label:'待登记'},
            {value:'suspended', label:'已停用'},
          ]}/>
          <Typography.Text type="secondary">{applicationRows.length === pool.applications.length ? `共 ${applicationRows.length} 个应用` : `显示 ${applicationRows.length} 个，全部 ${pool.applications.length} 个`}</Typography.Text>
        </Space>
        <Table<Application> size="small" rowKey={row=>row.project+'/'+row.environment} scroll={{x:980}} dataSource={applicationRows} pagination={false}
          locale={{emptyText: pool.applications.length ? '没有匹配的应用' : '暂无应用'}}
          onRow={row => ({onClick: () => setApplicationDetail(row), style: {cursor: 'pointer'}})}
          columns={[
            {title:'应用', render:(_,row)=>{const facts=applicationDetailFacts(row, pool.grants);return <Space direction="vertical" size={0}><span>{facts.project}</span><Typography.Text type="secondary">域名 {facts.domain}</Typography.Text></Space>}},
            {title:'仓库', dataIndex:'repository'},
            {title:'环境', dataIndex:'environment'},
            {title:'状态', render:(_,row)=><Tag>{applicationStatusLabel(applicationStatus(row))}</Tag>},
            {title:'授权实例', render:(_,row)=>{const agents=applicationDetailFacts(row, pool.grants).agents;return agents.length?agents.join('、'):'未授权'}},
            {title:'应用版本', render:(_,row)=>applicationDetailFacts(row, pool.grants).appVersion},
            {title:'基座版本', render:(_,row)=>applicationDetailFacts(row, pool.grants).foundationVersion},
            {title:'操作', render:(_,row)=><Button size="small" autoInsertSpace={false} onClick={event=>{event.stopPropagation();setApplicationDetail(row)}}>详情</Button>},
          ]}/>
      </Card> : <Card title="应用授权" size="small" extra={<Button disabled={saving} onClick={()=>openEditor('application')}>登记应用</Button>}>
        <Table<Application> size="small" rowKey={row=>row.project+'/'+row.environment} scroll={{x:740}} dataSource={pool.applications} pagination={false} columns={[
          {title:'应用',dataIndex:'project'},{title:'仓库',dataIndex:'repository'},{title:'环境',dataIndex:'environment'},{title:'登记',dataIndex:'enrolled',render:v=>v?'已登记':'待登记'},
          {title:'调度',dataIndex:'suspended',render:value=>value?<Tag>已停用</Tag>:<Tag color="success">启用</Tag>},
          {title:'授权实例',render:(_,row)=><Space wrap>{pool.grants.filter(g=>g.project===row.project&&g.environment===row.environment).map(g=><Tag key={g.agent}>{g.agent} <Button size="small" type="link" danger disabled={saving} onClick={()=>openEditor('authorization',{lifecycle:row.lifecycle,project:row.project,environment:row.environment,agent:g.agent,enabled:false},['project','environment','agent'])}>撤销</Button></Tag>)}{!pool.grants.some(g=>g.project===row.project&&g.environment===row.environment)&&'未授权'}</Space>},
          {title:'操作',render:(_,row)=><Space wrap>
            <Button size="small" disabled={saving||!row.enrolled} onClick={()=>openEditor('authorization',{lifecycle:row.lifecycle,project:row.project,environment:row.environment,enabled:true},['project','environment'])}>授权实例</Button>
            {!protectedApplication(row) && <>
              <Button size="small" disabled={saving} onClick={()=>confirmControl(row.suspended?'启用应用':'停用应用', row.suspended?'恢复后需要重新登记该应用自己的凭据和授权。':'停用会撤销该应用的专属凭据、授权和调度，保留历史执行记录。', {action:'application_control', values:{project:row.project, environment:row.environment, action:row.suspended?'enable':'disable'}}, '应用状态已更新。')}>{row.suspended?'启用':'停用'}</Button>
              <Button size="small" danger disabled={saving} onClick={()=>confirmControl('删除应用', '删除前会检查待领取和执行中的任务。历史执行与审计保留。不删除远端仓库，也不删除其他应用的共用凭据。', {action:'application_control', values:{project:row.project, environment:row.environment, action:'remove'}}, '应用已从当前列表移除，审计记录已保留。')}>删除</Button>
            </>}
          </Space>},
        ]}/>
      </Card>}
      {section === 'applications' && <Drawer title="添加应用" width="min(460px,100vw)" open={addOpen} onClose={()=>{if(!saving)setAddOpen(false)}} maskClosable={!saving} keyboard={!saving} closable={!saving}>
        <Form layout="vertical" onFinish={registerApplication} preserve={false} initialValues={{environment:'preview'}} disabled={saving || !pool}>
          <Alert type="info" showIcon style={{marginBottom:12}} message="只调用当前授权服务的登记接口。登记后状态保持待登记，不签发安装凭据，也不启动初始化。"/>
          <Form.Item name="project" label="应用标识" rules={[{required:true, whitespace:true}]}><Input autoComplete="off"/></Form.Item>
          <Form.Item name="environment" label="环境" rules={[{required:true}]}><Select options={environments}/></Form.Item>
          <Form.Item name="repository" label="仓库" rules={[{required:true, whitespace:true}]}><Input autoComplete="off" placeholder="owner/name"/></Form.Item>
          {addError && <Alert type="error" showIcon message={addError} style={{marginBottom:12}}/>}
          <Space><Button htmlType="submit" type="primary" autoInsertSpace={false} loading={saving}>登记</Button><Button autoInsertSpace={false} disabled={saving} onClick={()=>setAddOpen(false)}>取消</Button></Space>
        </Form>
      </Drawer>}
      {detailFacts && <Drawer title="应用详情" width="min(460px,100vw)" open onClose={()=>setApplicationDetail(null)}>
        <Space direction="vertical" size="middle" style={{width:'100%'}}>
          <Alert type="info" showIcon message="域名、版本、当前任务和最近观测没有出现在当前授权接口里时，显示未采集。"/>
          <Descriptions column={1} size="small">
            <Descriptions.Item label="名称">{detailFacts.project}</Descriptions.Item>
            <Descriptions.Item label="域名">{detailFacts.domain}</Descriptions.Item>
            <Descriptions.Item label="仓库">{detailFacts.repository}</Descriptions.Item>
            <Descriptions.Item label="环境">{detailFacts.environment}</Descriptions.Item>
            <Descriptions.Item label="状态">{detailFacts.status}</Descriptions.Item>
            <Descriptions.Item label="生命周期">{lifecycleFact}</Descriptions.Item>
            <Descriptions.Item label="调度">{detailFacts.scheduling}</Descriptions.Item>
            <Descriptions.Item label="授权实例">{detailFacts.agents.length ? detailFacts.agents.join('、') : '未授权'}</Descriptions.Item>
            <Descriptions.Item label="应用版本">{detailFacts.appVersion}</Descriptions.Item>
            <Descriptions.Item label="基座版本">{detailFacts.foundationVersion}</Descriptions.Item>
            <Descriptions.Item label="运行 SHA">{detailFacts.runningSha}</Descriptions.Item>
            <Descriptions.Item label="当前任务">{detailFacts.currentTask}</Descriptions.Item>
            <Descriptions.Item label="最近观测">{detailFacts.observedAt}</Descriptions.Item>
          </Descriptions>
        </Space>
      </Drawer>}
      {section !== 'applications' && <Card title="任务来源" size="small" extra={<Space wrap><Button disabled={saving} onClick={()=>openEditor('github_budget')}>接口凭据绑定</Button><Button disabled={saving} onClick={()=>openEditor('source')}>添加来源</Button></Space>}>
        <Table<Source> size="small" rowKey={row=>[row.project,row.environment,row.id].join('/')} scroll={{x:1280}} dataSource={pool.sources} pagination={false} columns={[
          {title:'应用 / 环境',render:(_,row)=>[row.project,row.environment].join(' / ')},{title:'来源',dataIndex:'id'},
          {title:'类型',dataIndex:'kind',render:value=>sourceKinds.find(item=>item.value===value)?.label??value},
          {title:'地址',dataIndex:'location'},{title:'领取范围',dataIndex:'scope'},
          {title:'最近轮询',dataIndex:'since',render:value=>value?new Date(value).toLocaleString('zh-CN',{hour12:false}):'尚未成功'},
          {title:'下次触发',dataIndex:'next_trigger',render:value=>value??'—'},
          {title:'状态',dataIndex:'enabled',render:value=>value===0?<Tag>已停用</Tag>:<Tag color="success">启用</Tag>},
          {title:'操作',render:(_,row)=>{
            const scope={project:row.project,environment:row.environment,source:row.id}
            const formal=protectedApplication({project:row.project??'', repository:row.location})
            return <Space wrap>
              <Button size="small" disabled={saving||!row.project||!row.environment} onClick={()=>openEditor('source',{...scope,kind:row.kind,location:row.location,scope:row.scope},['project','environment','source'])}>编辑</Button>
              {row.kind==='github' && <Button size="small" disabled={saving||!row.project} onClick={()=>confirmControl('切换为 Gitea', '这会把该来源的存储类型改为 Gitea，轮询按这条记录访问 Gitea，而不是只改页面上的名称。', {action:'source_control', values:{...scope, action:'use_gitea'}}, '任务来源已切换为 Gitea。')}>切换为 Gitea</Button>}
              {!formal && <>
                <Button size="small" disabled={saving||!row.project} onClick={()=>confirmControl(row.enabled===0?'启用来源':'停用来源', '停用后不再从该来源领取新任务。已有执行记录保留。', {action:'source_control', values:{...scope, action:row.enabled===0?'enable':'disable'}}, '任务来源状态已更新。')}>{row.enabled===0?'启用':'停用'}</Button>
                <Button size="small" danger disabled={saving||!row.project} onClick={()=>confirmControl('删除来源', '删除前会检查该来源是否仍有待领取或执行中的任务。历史事件保留。', {action:'source_control', values:{...scope, action:'remove'}}, '任务来源已删除，历史记录已保留。')}>删除</Button>
              </>}
            </Space>
          }},
        ]}/>
        {pool.registration_audit && pool.registration_audit.length>0 && <Table<Audit> size="small" title={()=>'登记审计'} rowKey={row=>[row.at,row.project,row.subject,row.action].join('/')} dataSource={pool.registration_audit} pagination={false} columns={[
          {title:'时间',dataIndex:'at'},{title:'应用',render:(_,row)=>row.project+' / '+row.environment},{title:'对象',dataIndex:'subject'},{title:'动作',dataIndex:'action'},{title:'记录',dataIndex:'detail'},
        ]}/>}
      </Card>}
    </>}
    <Drawer title={commandLabels[command]??'Agent 配置'} width="min(460px,100vw)" open={Boolean(editor)} onClose={()=>{if(!saving)setEditor(null)}} maskClosable={!saving} keyboard={!saving} closable={!saving}>
      {!pool&&<Alert type="warning" message="资源池暂不可用，配置不可提交。"/>}
      {editor && pool && <Form layout="vertical" onFinish={save} preserve={false} initialValues={{enabled:true,...editor.values}} disabled={saving}>
        {command === 'account' && field('account', '账户标识')}
        {(command === 'capacity' || command === 'account') && <Form.Item name="concurrency" label="最大并发"
          rules={[{required: true}]}><InputNumber min={1} max={256} precision={0} /></Form.Item>}
        {command === 'agent' && <>
          {field('agent', '实例标识')}{field('vendor', '提供方')}
          <Form.Item name="account" label="共享账户" rules={[{required: true}]}>
            <Select options={pool.accounts.map(account => ({value: account.id}))} />
          </Form.Item>
          <Form.Item name="model" label="模型"><Input placeholder="默认" /></Form.Item>
          <Form.Item name="effort" label="推理强度"><Select allowClear options={['low','medium','high','xhigh'].map(value => ({value}))} /></Form.Item>
        </>}
        {['source', 'authorization', 'application', 'github_budget'].includes(command) && scope}
        {command === 'github_budget' && <>
          <Form.Item name="consumer" label="调用方" rules={[{required:true}]}><Select options={['source','feedback','core','delivery','upgrade','macci'].map(value => ({value}))}/></Form.Item>
          {field('subject', '接口凭据主体')}
          <Form.Item name="reserve" label="为交付预留的请求" rules={[{required:true}]}><InputNumber min={0} max={1000}/></Form.Item>
        </>}
        {command === 'application' && field('repository', 'Gitea 仓库')}
        {command === 'authorization' && <Form.Item name="agent" label="实例" rules={[{required: true}]}>
          <Select disabled={editor.locked.includes('agent')} options={pool.agents.map(agent => ({value: agent.id, label: agent.id + (agent.enabled ? ' · 启用' : ' · 停用')}))} />
        </Form.Item>}
        {command === 'source' && <>
          {field('source', '来源标识')}
          <Form.Item name="kind" label="来源类型" rules={[{required: true}]}>
            <Select options={sourceKinds} />
          </Form.Item>
          {field('location', '仓库或地址')}{field('scope', '领取标签或来源范围')}
        </>}
        {(command === 'agent' || command === 'authorization') &&
          <Form.Item name="enabled" label={command === 'agent' ? '启用实例' : '授予权限'} valuePropName="checked"><Switch /></Form.Item>}
        {error && <Alert type="error" message={error} />}
        <Space><Button htmlType="submit" type="primary" loading={saving}>保存配置</Button><Button disabled={saving} onClick={()=>setEditor(null)}>取消</Button></Space>
      </Form>}
    </Drawer>
    {project && <Card title={project.project + ' · ' + project.environment}>
      <Alert type="info" showIcon style={{marginBottom:12}} message="全局调度策略由基座管理。当前应用只能使用已授权的 Agent，不能修改优先级、并行或转派配置。" />
      <Typography.Paragraph>{project.repository}</Typography.Paragraph>
      {project.delivery && <Space wrap>
        <Typography.Text code>{project.delivery.merge}</Typography.Text>
        {project.delivery.state === 'preview' && <Button type="primary" loading={acting}
          onClick={() => void act({action: 'accept', values: {merge: project.delivery?.merge}})}>验收并发布 Main</Button>}
        {['recovering', 'recovering_accepted'].includes(project.delivery.state) && <Tag color="warning">Preview 正在恢复，暂停验收及发布</Tag>}
        {project.delivery.state === 'changed' && <Tag color="error">Preview 分支已变化，原验收失效</Tag>}
        {project.delivery.state === 'accepted' && <Tag color="processing">正在发布 Main</Tag>}
        {project.delivery.state === 'complete' && <Tag color="success">已发布并复核</Tag>}
      </Space>}
      {projectMessage && <Typography.Paragraph role="status">{projectMessage}</Typography.Paragraph>}
      <Space wrap>{project.sources.map(source => <Tag key={source.id}>{source.id} · {source.scope}</Tag>)}</Space>
      <Table<Execution> size="small" rowKey="id" dataSource={project.executions} columns={[
        {title: '任务', render: (_, row) => row.title || row.task}, {title: '状态', dataIndex: 'state', render: (_, row) => postureText(row)},
        {title: '实例', dataIndex: 'agent'}, {title: '会话', dataIndex: 'session'},
        {title: '诊断', render: (_, row) => reasons[row.hold_reason || ''] || reasons[row.reason || ''] || (row.state === 'pending' ? '等待执行实例领取' : '—')},
        {title: '操作', render: (_, row) => <Space>
          {row.state === 'pending' && <Button disabled={acting} size="small"
            onClick={() => void act({action: 'run', values: {id: row.id}})}>立即执行</Button>}
          {(row.state === 'pending' || (row.state === 'leased' && !row.reason?.startsWith('operator_'))) &&
            <Button size="small" disabled={acting} onClick={() => void act({action: 'control', values: {id: row.id, action: 'pause'}})}>暂停</Button>}
          {row.state === 'stopped' && row.reason === 'operator_paused' &&
            <Button size="small" disabled={acting} onClick={() => void act({action: 'control', values: {id: row.id, action: 'resume'}})}>继续</Button>}
          {row.state === 'pending' && <Button size="small" disabled={acting}
            onClick={() => void act({action: 'control', values: {id: row.id, action: 'cancel'}})}>取消执行</Button>}
          <Button size="small" onClick={() => {setInstructionJob(row); setInstruction(''); setInstructionId(crypto.randomUUID())}}>发指令</Button>
          <Button size="small" onClick={() => setDetailId(row.id)}>执行记录</Button>
        </Space>},
      ]} />
      {instructionJob && <Space direction="vertical" style={{width: '100%'}}>
        <Typography.Text>执行 #{instructionJob.id} 的后续指令</Typography.Text>
        <Input.TextArea aria-label="后续指令" value={instruction} maxLength={2000}
          onChange={event => {setInstruction(event.target.value); setInstructionId(crypto.randomUUID())}} />
        <Space>
          <Button disabled={!instruction.trim()} loading={acting} type="primary"
            onClick={() => void act({action: 'instruction', values: {id: instructionJob.id,
              instruction_id: instructionId, text: instruction}})}>发送</Button>
          <Button onClick={() => setInstructionJob(null)}>关闭</Button>
        </Space>
      </Space>}
      <Table size="small" title={() => '执行日志'} rowKey="sequence" dataSource={project.logs} columns={[
        {title: '时间', dataIndex: 'timestamp', render: value => new Date(value * 1000).toLocaleTimeString()},
        {title: '执行', dataIndex: 'execution'}, {title: '事件', dataIndex: 'stage', render: value => reasons[value] || value},
      ]} />
      <Drawer title="任务执行记录" width="min(460px,100vw)" open={detail!==null} onClose={()=>setDetailId(null)}>
        {detail ? <Space direction="vertical" size="middle" style={{width:'100%'}}>
          <Typography.Text strong>{detail.title || detail.task}</Typography.Text>
          <Typography.Text>执行 ID：{detail.id}</Typography.Text>
          <Typography.Text>Agent：{detail.agent ?? '未分配'}</Typography.Text>
          <Tag color={postureColor(detail)}>{postureText(detail)}</Tag><ExecutionFacts row={detail}/>
          {detail.progress_summary && <Typography.Text>开发检查点：{detail.progress_summary}</Typography.Text>}
          <Typography.Text type="secondary">领取、执行、恢复、转派和完成按实际记录展示。</Typography.Text>
          {executionEvents(detail, project.logs).length ? executionEvents(detail, project.logs).map(item => <Card key={item.sequence + '-' + item.timestamp} size="small">
            <Typography.Text>{reasons[item.stage] ?? item.stage}</Typography.Text>
            <div><Typography.Text type="secondary">{new Date(item.timestamp * 1000).toLocaleString('zh-CN', {hour12:false})}</Typography.Text></div>
          </Card>) : <Empty description="暂无本次执行事件" />}
        </Space> : <Empty description="当前快照未包含该执行记录" />}
      </Drawer>
    </Card>}
  </Space>
}

type BudgetWindow = {
  project?: string; environment?: string; subject?: string; consumer: string; bucket: string | null
  limit: number | null; remaining: number | null; used: number | null; reset: number | null; retry_at: number
}
type BudgetMetric = {
  project: string; environment: string; consumer: string; bucket: string; operation: string; repository: string; subject?: string
  admitted: number; requests: number; errors: number; denied: number; cache_hits: number
}
type BudgetSnapshot = {
  windows: BudgetWindow[]; metrics: BudgetMetric[]
  runtime?: 'disabled' | 'unbound' | 'enabled' | 'unavailable'; missing?: string[]
}

export function GitHubBudget({load}: {load: (signal: AbortSignal) => Promise<BudgetSnapshot>}) {
  const loader = useRef(load)
  loader.current = load
  const [state, setState] = useState<BudgetSnapshot | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [now, setNow] = useState(Date.now() / 1000)
  useEffect(() => {
    const pending = new AbortController()
    const refresh = async () => {
      try {
        const data = await loader.current(pending.signal)
        if (!pending.signal.aborted) { setState(data); setUnavailable(false) }
      } catch {
        if (!pending.signal.aborted) setUnavailable(true)
      }
    }
    void refresh()
    const poll = window.setInterval(refresh, 15000)
    const clock = window.setInterval(() => setNow(Date.now() / 1000), 1000)
    return () => { pending.abort(); window.clearInterval(poll); window.clearInterval(clock) }
  }, [])
  const local = (value: number | null) => value ? new Date(value * 1000).toLocaleString() : '未知'
  return <Space direction="vertical" style={{width:'100%'}}>
    {unavailable && <Alert type="warning" message={state ? '额度状态暂不可用，显示最近记录' : '共享额度状态暂不可用'}/>}
    {!unavailable && state?.runtime === 'disabled' && <Alert type="warning" message="当前 Web 进程未启用共享额度"/>}
    {!unavailable && state?.runtime === 'unbound' && <Alert type="warning" message={`当前 Web 调用缺少额度绑定（${state.missing?.join('、')}），相关 Gitea 请求会延后`}/>}
    {!unavailable && state?.runtime === 'unavailable' && <Alert type="warning" message="当前 Web 进程无法核验额度配置，相关 Gitea 请求会延后"/>}
    {!unavailable && state?.runtime === 'enabled' && <Typography.Text type="success">当前 Web 进程已启用共享额度</Typography.Text>}
    {!state?.windows.length && !unavailable && <Typography.Text type="secondary">当前实例暂无已登记的 接口凭据</Typography.Text>}
    {!!state?.windows.length && <Table<BudgetWindow> size="small" pagination={false} dataSource={state.windows}
      rowKey={row => [row.project,row.environment,row.consumer,row.bucket].join('/')} columns={[
        {title:'调用方', render: (_, row) => [row.project,row.consumer].filter(Boolean).join(' · ')},
        {title:'资源桶', dataIndex:'bucket', render: value => value ?? '未知'},
        {title:'剩余 / 上限', render: (_, row) => (row.remaining ?? '未知') + ' / ' + (row.limit ?? '未知')},
        {title:'已用', dataIndex:'used', render: value => value ?? '未知'},
        {title:'重置时间', dataIndex:'reset', render: local},
        {title:'冷却', render: (_, row) => row.retry_at > now
          ? local(row.retry_at) + '（' + Math.ceil(row.retry_at - now) + ' 秒后自动重试）'
          : row.limit === null ? '未知' : '可用'},
      ]}/>}
    {!!state?.metrics.length && <Table<BudgetMetric> size="small" pagination={false} dataSource={state.metrics}
      rowKey={row => [row.project,row.environment,row.consumer,row.bucket,row.operation,row.subject].join('/')} columns={[
        {title:'仓库与调用方', render: (_, row) => [row.repository,row.consumer,row.subject].filter(Boolean).join(' · ')},
        {title:'资源桶', dataIndex:'bucket'}, {title:'操作', dataIndex:'operation'}, {title:'请求尝试', dataIndex:'requests'},
        {title:'缓存命中', dataIndex:'cache_hits'}, {title:'错误', dataIndex:'errors'},
        {title:'延后', dataIndex:'denied'},
        {title:'未确认', render: (_, row) => row.admitted - row.requests},
      ]}/>}
  </Space>
}
