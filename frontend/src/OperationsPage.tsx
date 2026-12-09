import { useState } from 'react'
import { Alert, Button, Card, Descriptions, Drawer, Empty, Flex, Input, List, Modal, Select, Space, Table, Tag, Typography } from 'antd'

type Operation = { at: string; code: string; sha: string; detail?: string }
type ReleaseNote = { version: string; title: string; changes: string[]; validation?: string; date?: string; summary?: string; acceptance_required?: boolean; acceptance_status?: string; validation_steps?: string[]; validation_note?: string; reference_url?: string }
type CandidateUpdate = {number:number;title:string;url:string;body?:string;test_state?:string|null;published_in_main?:boolean;acceptance_decision?:string|null;version?:string}
export type ReleaseHistory = {
  candidate_mode?:boolean
  versions_by_sha?:Record<string,string>
  candidate_updates?:Record<string,CandidateUpdate>
  version: string
  running_sha: string
  releases: ReleaseNote[]
  deployments: Operation[]
  acceptance?: { enabled: boolean; state: 'unavailable' | 'not_requested' | 'queued' | 'published' | 'blocked' | 'unknown' | 'rejected'; decision?: 'accepted' | 'rejected'; authorization_recorded?: boolean; attachments?: {id:string;url:string}[]; issue?: number | null; issue_url?: string | null; ready?: boolean; reason?: string; preview_sha?: string; main_sha?: string; is_published?: boolean; features?: {pr?: unknown; title?: unknown; source?: unknown; url?: unknown}[]; features_unavailable?: boolean; baseline_carried?: boolean }
  stale?: boolean
  sync_status?: {state:string;stale:boolean;last_attempt_at?:string|null;last_success_at?:string|null;sanitized_error?:string|null}
}
export type AcceptanceSubmission = { state: 'unavailable' | 'not_requested' | 'queued' | 'published' | 'blocked' | 'unknown' | 'rejected'; issue?: number | null; projection_refresh?: { state: string } }
type QueueJob = { id:string; state:string; head:string|null; base:string|null; created:number|null; expires:number|null }
type QueueEvent = { seq:number; job:string; event:string; at:number|null }
type QueueDiagnostics = { state:string; version:string|null; jobs:QueueJob[]; events:QueueEvent[]; truncated:boolean }
type PreviewAttempt = {seq:number;pr:number;head:string;base:string;candidate:string;state:'PENDING'|'INTEGRATED'|'REJECTED';created:number;finished:number|null}
type PreviewAttempts = {state:string;attempts:PreviewAttempt[];truncated:boolean;source?:string;age_seconds?:number}
export type SystemLogs = { events: Operation[]; integration?:QueueDiagnostics; preview_attempts?:PreviewAttempts }

const attemptLabels = {PENDING:'待对账',INTEGRATED:'已确认集成',REJECTED:'明确拒绝'}
function PreviewAttemptDiagnostics({data,onOpenTasks,onRefresh,loading}:{data?:PreviewAttempts;onOpenTasks:()=>void;onRefresh:()=>void;loading:boolean}) {
  const [state,setState]=useState<string>('all')
  const [selected,setSelected]=useState<PreviewAttempt|null>(null)
  const records=data?.attempts??[]
  const pending=records.filter(r=>r.state==='PENDING').length
  if (!data || data.state === 'not_configured') return null
  return <Card size="small" title="宿主合并执行回执" extra={<Select size="small" value={state} onChange={setState} options={[{value:'all',label:'全部状态'},...Object.entries(attemptLabels).map(([value,label])=>({value,label}))]} />}>
    {data?.state!=='available'?<Typography.Text type="secondary">{data?.state==='not_configured'?'尚未配置宿主回执来源':data?.state==='stale'?'宿主回执已过期，等待新心跳':'宿主回执暂不可用'}</Typography.Text>:<Space direction="vertical" style={{width:'100%'}}>
      {pending>0&&<Alert type="warning" showIcon message="存在未确认合并结果，等待宿主对账；不得直接重复推送。" action={<Button size="small" loading={loading} onClick={onRefresh}>刷新回执</Button>} />}
      <Typography.Text type="secondary">来源：{data.source==='hostops'?'认证宿主心跳':'本机只读记录'}{data.age_seconds!==undefined?` · ${data.age_seconds}秒前`:''}</Typography.Text>
      {data.truncated&&<Typography.Text type="secondary">仅展示最近有限条执行记录</Typography.Text>}
      <Table<PreviewAttempt> size="small" rowKey="seq" dataSource={records.filter(r=>state==='all'||r.state===state)} pagination={{pageSize:5}} scroll={{x:650}} columns={[
        {title:'PR',dataIndex:'pr',render:(v:number)=>'#'+v},
        {title:'状态',dataIndex:'state',render:(v:PreviewAttempt['state'])=><Tag color={v==='PENDING'?'warning':v==='INTEGRATED'?'success':'error'}>{attemptLabels[v]}</Tag>},
        {title:'候选 SHA',dataIndex:'candidate',render:(v:string)=><code title={v}>{v.slice(0,8)}</code>},
        {title:'开始时间',dataIndex:'created',render:queueTime},
        {title:'结束时间',dataIndex:'finished',render:queueTime},
        {title:'操作',render:(_:unknown,row:PreviewAttempt)=><Button type="link" onClick={()=>setSelected(row)}>详情</Button>}
      ]}/>
      <Typography.Text type="secondary">宿主回执仅证明合并结果，不代表部署、验收或正式发布成功。</Typography.Text>
    </Space>}
    <Space wrap style={{marginTop:12}}>
      <Button loading={loading} onClick={onRefresh}>刷新诊断（只读）</Button>
      <Button onClick={onOpenTasks}>打开任务看板 / 人工干预</Button>
    </Space>
    <Drawer title="宿主执行回执详情" width="min(460px,100vw)" open={selected!==null} onClose={()=>setSelected(null)}>
      {selected&&<Descriptions column={1} size="small" items={[
        {key:'pr',label:'PR',children:'#'+selected.pr},
        {key:'state',label:'状态',children:attemptLabels[selected.state]},
        ...(['head','base','candidate'] as const).map(k=>({key:k,label:k,children:<Typography.Text code copyable>{selected[k]}</Typography.Text>})),
        {key:'created',label:'开始',children:queueTime(selected.created)},
        {key:'finished',label:'结束',children:queueTime(selected.finished)}
      ]}/>}
    </Drawer>
  </Card>
}

const queueStateLabels:Record<string,string> = { QUEUED:'等待领取', CLAIMED:'已领取', PREPARED:'候选已准备', UNKNOWN:'结果未知 · 等待对账', INTEGRATED:'已集成', CANCELLED:'已取消' }
const queueTime = (value:number|null) => value===null ? '未记录' : new Date(value*1000).toLocaleString()
function IntegrationDiagnostics({ data }: {data?:QueueDiagnostics}) {
  if (!data || data.state === 'not_configured' || data.state === 'not_initialized') return null
  if (data.state !== 'available') return <Card size="small" title="集成队列诊断"><Typography.Text type="secondary">{data?.state==='not_configured'?'尚未配置队列证据源':data?.state==='not_initialized'?'队列尚未初始化':'队列证据暂不可用'}</Typography.Text></Card>
  return <Card size="small" title={'集成队列诊断 · '+data.version}>
    <Space direction="vertical" size="middle" style={{width:'100%'}}>
      {data.truncated && <Alert type="info" message="仅展示最近 100 条任务和事件" />}
      <Table<QueueJob> size="small" rowKey="id" dataSource={data.jobs} pagination={{pageSize:5}} scroll={{x:650}} columns={[
        {title:'任务',dataIndex:'id'},
        {title:'状态',dataIndex:'state',render:(v:string)=><Tag color={v==='UNKNOWN'?'warning':v==='INTEGRATED'?'success':'default'}>{queueStateLabels[v]??v}</Tag>},
        {title:'Head',dataIndex:'head',render:(v:string|null)=>v?.slice(0,8)??'未记录'},
        {title:'Base',dataIndex:'base',render:(v:string|null)=>v?.slice(0,8)??'未记录'},
        {title:'租约截止',dataIndex:'expires',render:queueTime}
      ]} />
      <Table<QueueEvent> size="small" rowKey="seq" dataSource={data.events} pagination={{pageSize:5}} scroll={{x:550}} columns={[
        {title:'事件时间',dataIndex:'at',render:queueTime},
        {title:'任务',dataIndex:'job'},
        {title:'执行事件',dataIndex:'event'}
      ]} />
      <Typography.Text type="secondary">只读执行证据；候选准备完成不代表测试、合并或部署成功。</Typography.Text>
    </Space>
  </Card>
}

const labels: Record<string, string> = {
  host_test_case_failed: '宿主测试用例失败',
  frontend_compile_failed: '前端编译失败',
  startup_ok: '启动自检通过',
  schema_check_failed: '数据库迁移检查失败',
  frontend_missing: '缺少前端构建产物',
  install_ok: '安装通过本机健康检查',
  install_failed: '安装健康检查失败',
  update_ok: '更新通过本机健康检查',
  update_blocked: '更新等待数据库迁移',
  update_started: '更新检查开始', update_candidate: '取得目标提交', update_dependencies: '依赖检查',
  update_test_build: '测试与构建', update_restarting: '重启与健康检查', update_locked: '更新锁已占用',
  update_no_change: '已检查，无新提交', update_held: '失败提交暂缓更新', update_preflight_failed: '更新前置检查失败',
  update_fetch_failed: '拉取失败', update_dependencies_failed: '依赖检查失败', update_schema_failed: '数据库检查失败',
  update_test_build_failed: '测试或构建失败', update_restart_failed: '重启或健康验证失败',
  rollback: '发布失败，已尝试回退',
  rollback_ok: '回滚后服务已恢复',
  rollback_failed: '回滚后服务未恢复',
  feedback_ok: '反馈已同步到 Gitea',
  feedback_failed: '反馈同步失败',
}

function diagnosticExplanation(row: Operation): string {
  if (row.code === 'host_test_case_failed' && row.detail) return '失败用例：' + row.detail
  if (row.code === 'frontend_compile_failed' && row.detail) return '编译位置：' + row.detail
  if (row.code === 'update_test_build_failed') return row.detail === 'host_test_failed' ? '宿主测试失败；请查看同一提交的失败用例。' : row.detail === 'frontend_build_failed' ? '前端构建失败；请查看同一提交的编译错误。' : '测试或构建失败，历史记录未保存具体输出。'
  if (row.detail) return row.detail
  const explanations: Record<string,string> = {
    rollback_failed: '回滚后的服务健康检查未通过；原始检查输出未保存。',
    update_restart_failed: '重启或健康检查失败；原始检查输出未保存。',
    update_dependencies_failed: '依赖安装失败；原始安装输出未保存。',
    update_schema_failed: '数据库结构检查失败；请核对迁移状态。',
    update_preflight_failed: '部署前置检查失败；原始检查输出未保存。',
    feedback_failed: '反馈同步失败；原始接口错误未保存。',
  }
  return explanations[row.code] ?? (diagnosticSeverity(row.code) === 'error' ? '历史事件未采集具体错误，无法还原。' : '—')
}

function OperationTable({ records, loading, onDetails }: { records: Operation[]; loading: boolean; onDetails?: (row: Operation) => void }) {
  return <Table
    rowKey={(_, index) => String(index)}
    size="small"
    loading={loading}
    dataSource={records}
    locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无记录" /> }}
    scroll={{ x: 480 }}
    columns={[
      { title: '时间', dataIndex: 'at', width: 180, render: (at: string) => new Date(at).toLocaleString('zh-CN', { hour12: false }) },
      { title: '事件', dataIndex: 'code', render: (code: string) => <Tag color={
        diagnosticSeverity(code) === 'error' ? 'error' : diagnosticSeverity(code) === 'warning' ? 'warning' : diagnosticSeverity(code) === 'success' ? 'success' : 'default'
      }>{labels[code] ?? code}</Tag> },
      { title: '错误详情', render: (_,row) => <Typography.Text style={{overflowWrap:'anywhere'}}>{diagnosticExplanation(row)}</Typography.Text> },
      { title: '关联提交', dataIndex: 'sha', width: 120, render: (sha: string) => <code title={sha}>{sha.slice(0, 10)}</code> },
      ...(onDetails ? [{ title: '操作', key: 'action', width: 80, render: (_: unknown, row: Operation) => <Button type="link" onClick={() => onDetails(row)}>详情</Button> }] : []),
    ]}
  />
}

type RefreshProps = { loading: boolean; onRefresh: () => void }

function acceptanceTag(release: ReleaseNote) {
  if (release.acceptance_status === 'accepted') return <Tag color="success">验收已通过</Tag>
  if (release.acceptance_required) return <Tag color="warning">需要验收</Tag>
  if (release.acceptance_status === 'observed') return <Tag color="success">已有使用反馈</Tag>
  return <Tag>{release.acceptance_required === false ? '常规更新' : '验收状态未记录'}</Tag>
}

function safeReference(value?: string | null) {
  if (!value) return undefined
  try {
    const parsed = new URL(value)
    const github = parsed.protocol === 'https:' && parsed.hostname === 'github.com'
    const local = parsed.protocol === 'http:' && (parsed.hostname === '127.0.0.1' || parsed.hostname === 'localhost')
    return (github || local) && !parsed.username && !parsed.password ? parsed.href : undefined
  } catch { return undefined }
}

export function releaseEvidence(data: ReleaseHistory | null) {
  const valid = (value?: string) => typeof value === 'string' && /^[0-9a-f]{40}$/.test(value) ? value : '未记录'
  const running = valid(data?.running_sha)
  const preview = valid(data?.acceptance?.preview_sha)
  // A published acceptance proves the accepted running SHA, not an independently refreshed main head.
  const main = valid(data?.acceptance?.main_sha)
  const success = (data?.deployments ?? []).filter(row =>
    ['update_ok','install_ok'].includes(row.code) && valid(row.sha) !== '未记录' && Number.isFinite(Date.parse(row.at))
  ).sort((a,b)=>Date.parse(b.at)-Date.parse(a.at))[0]
  return {running,preview,main,deployedAt:success ? new Date(success.at).toLocaleString('zh-CN',{hour12:false}) : '未记录',deployedSha:valid(success?.sha)}
}

type ReleaseListRow={key:string;version?:string;title:string;sha?:string;at?:string;state:string;current?:boolean;note?:ReleaseNote;update?:CandidateUpdate}

export function releaseListRows(data:ReleaseHistory|null):ReleaseListRow[] {
  if(!data)return []
  const evidence=releaseEvidence(data)
  const valid=(sha:string)=>sha!=='未记录'
  const rows:ReleaseListRow[]=[]
  const currentNote=data.releases[0]?.version===data.version?data.releases[0]:undefined
  const add=(sha:string,state:string,current=false)=>{
    if(!valid(sha)||rows.some(row=>row.sha===sha))return
    const records=(data.deployments??[]).filter(row=>row.sha===sha&&['update_ok','install_ok','rollback','update_test_build_failed','update_restart_failed','rollback_failed'].includes(row.code)).sort((a,b)=>Date.parse(b.at)-Date.parse(a.at))
    const update=data.candidate_updates?.[sha]
    rows.push({key:sha,sha,state:state==='deployed'&&update?.published_in_main?'published':state,current,version:current?data.version:data.versions_by_sha?.[sha]??update?.version,note:current&&!data.candidate_mode?currentNote:undefined,update,title:update?.title||(current?(data.candidate_mode?'当前运行提交':currentNote?.title??'当前运行版本'):state==='candidate'?'最新 Preview 候选':state==='published'?'Main 正式发布':'部署记录'),at:records[0]?.at})
  }
  add(evidence.running,evidence.running===evidence.main?'published':'current',true)
  add(evidence.preview,'candidate')
  add(evidence.main,'published')
  for(const event of [...(data.deployments??[])].sort((a,b)=>Date.parse(b.at)-Date.parse(a.at))){
    if(!/^[0-9a-f]{40}$/.test(event.sha))continue
    if(['update_ok','install_ok'].includes(event.code))add(event.sha,'deployed')
    else if(['rollback','update_test_build_failed','update_restart_failed','rollback_failed'].includes(event.code))add(event.sha,'failed')
  }
  data.releases.forEach((note,i)=>{if(note===currentNote&&rows.some(r=>r.current))return;rows.push({key:'note-'+i+'-'+note.version,version:note.version,title:note.title,state:'history',note})})
  return rows.sort((a,b)=>Number(Boolean(b.current))-Number(Boolean(a.current)) || (Date.parse(b.at??'')||0)-(Date.parse(a.at??'')||0))
}

export function acceptanceConfirmationError(confirm: {sha: string; version: string} | null, data: ReleaseHistory | null, canAccept: boolean) {
  if (!confirm || !canAccept || data?.running_sha !== confirm.sha || data?.version !== confirm.version) {
    return '运行版本或候选状态已变化，请刷新后重新验收'
  }
  return null
}

export function acceptanceFeatures(data: ReleaseHistory | null) {
  const raw = Array.isArray(data?.acceptance?.features) ? data.acceptance.features : []
  const unavailable = data?.acceptance?.features_unavailable === true
  const items: {pr: number | null; title: string; source: string; url?: string}[] = []
  if (!unavailable) {
    for (const row of raw.slice(0, 50)) {
      if (!row || typeof row !== 'object') continue
      const title = typeof row.title === 'string' ? row.title.split('\n')[0].slice(0, 160).trim() : ''
      if (!title) continue
      const pr = typeof row.pr === 'number' && Number.isInteger(row.pr) && row.pr > 0 && row.pr < 10000000 ? row.pr : null
      const source = row.source === 'gitea' || row.source === 'github' || row.source === 'legacy_import' || row.source === 'unlinked'
        ? row.source : (pr ? 'github' : 'unlinked')
      const url = typeof row.url === 'string' && /^(https:\/\/github\.com\/|http:\/\/127\.0\.0\.1:\d+\/|http:\/\/localhost:\d+\/)/.test(row.url) ? row.url : undefined
      items.push({pr, title, source, url})
    }
  }
  return {items, unavailable, capped: !unavailable && raw.length >= 50}
}

function featureMark(item: {pr: number | null; title: string; source: string; url?: string}) {
  if (item.source === 'legacy_import') return <Tag>历史暂缓导入</Tag>
  if (!item.pr) return <Tag>未关联 PR</Tag>
  const href = item.url ?? (item.source === 'gitea' ? undefined : 'https://github.com/layho/web-app-init-base-env/pull/' + item.pr)
  if (!href) return <Tag>未关联 PR</Tag>
  const label = item.source === 'github' ? `历史 PR #${item.pr}` : `PR #${item.pr}`
  return <Typography.Link href={href} target="_blank" rel="noreferrer">{label}</Typography.Link>
}

function FeatureInventory({data}:{data:ReleaseHistory}) {
  const acceptance = data.acceptance
  if (!acceptance?.enabled) return null
  const view = acceptanceFeatures(data)
  const main = typeof acceptance.main_sha === 'string' && /^[0-9a-f]{40}$/.test(acceptance.main_sha) ? acceptance.main_sha : ''
  const running = /^[0-9a-f]{40}$/.test(data.running_sha) ? data.running_sha : ''
  const same = Boolean(main && running && main === running)
  return <Card size="small" title="自 Main 起的累计功能">
    {acceptance.baseline_carried && <Alert style={{marginBottom:8}} type="info" showIcon message="先前验收已因发布基线变化结转，可对当前运行候选重新验收。" />}
    {view.unavailable ? <Alert type="warning" showIcon message="累计功能清单暂时无法取得。正式提交时会重新汇总；未取得清单不代表没有变更。" /> :
      same ? <Typography.Text type="secondary">当前运行与 Main 一致，没有待发布的累计功能。</Typography.Text> :
      <Flex vertical gap={8}>
        <Typography.Text type="secondary">清单对比已发布 Main {main ? main.slice(0, 10) : '未记录'} 与当前运行 {running ? running.slice(0, 10) : '未记录'}。尚未部署的更新 Preview 不计入。</Typography.Text>
        {view.items.length === 0 ? <Typography.Text type="secondary">对比未列出可展示的变更。</Typography.Text> : <List size="small" dataSource={view.items} renderItem={item => <List.Item>
          {featureMark(item)}
          <Typography.Text style={{overflowWrap:'anywhere'}}>{item.title}</Typography.Text>
        </List.Item>} />}
        {view.capped && <Typography.Text type="secondary">仅展示前 50 项。</Typography.Text>}
      </Flex>}
  </Card>
}

export function ReleasePage({ data, loading, onRefresh, onAccept, onReject }: RefreshProps & { data: ReleaseHistory | null; onAccept: (sha: string, version: string) => Promise<AcceptanceSubmission>; onReject:(sha:string,version:string,reason:string,screenshots:string[])=>Promise<void> }) {
  const [releaseQuery,setReleaseQuery] = useState('')
  const [deployment, setDeployment] = useState<Operation | null>(null)
  const [accepting, setAccepting] = useState(false)
  const [confirm, setConfirm] = useState<{sha: string; version: string} | null>(null)
  const [acceptError, setAcceptError] = useState<string | null>(null)
  const [acceptSuccess, setAcceptSuccess] = useState<string | null>(null)
  const [acceptedSha, setAcceptedSha] = useState<string | null>(null)
  const [rejecting,setRejecting]=useState(false)
  const [rejectTarget,setRejectTarget]=useState<{sha:string;version:string}|null>(null)
  const [reason,setReason]=useState('')
  const [rejectError,setRejectError]=useState('')
  const acceptance = data?.acceptance
  const submittedForRunningSha = Boolean(data && acceptedSha === data.running_sha)
  const canReject=Boolean(!submittedForRunningSha&&acceptance?.enabled&&acceptance.state==='not_requested'&&acceptance.ready===true&&acceptance.is_published===false&&data&&/^[0-9a-f]{40}$/.test(data.running_sha)&&data.releases[0]?.acceptance_required)
  const showRejectAction = Boolean(canReject || submittedForRunningSha || acceptance?.state === 'queued')
  const canAccept = Boolean(!submittedForRunningSha&&acceptance?.enabled && acceptance.state === 'not_requested' && acceptance.ready === true && data && /^[0-9a-f]{40}$/.test(data.running_sha) && data.releases[0]?.acceptance_required && data.releases[0]?.version === data.version)
  const gateWarning = acceptance?.enabled && (Boolean(acceptance.reason) || (acceptance.state === 'not_requested' && !canAccept))
  function requestAcceptance() {
    if (!data || !canAccept) return
    setAcceptError(null)
    setAcceptSuccess(null)
    setConfirm({ sha: data.running_sha, version: data.version })
  }
  async function confirmAcceptance() {
    if (accepting) return
    const drift = acceptanceConfirmationError(confirm, data, canAccept)
    if (drift || !confirm) {
      setConfirm(null)
      setAcceptError(drift || '运行版本或候选状态已变化，请刷新后重新验收')
      return
    }
    setAccepting(true)
    setAcceptError(null)
    try {
      const result = await onAccept(confirm.sha, confirm.version)
      if (result.state !== 'queued' && result.state !== 'published') {
        setAcceptError(`验收未确认提交：服务端状态为“${result.state}”，请刷新并核对当前候选。`)
        return
      }
      setAcceptedSha(confirm.sha)
      setAcceptSuccess(result.state === 'published'
        ? `验收已通过；v${confirm.version} 已在 Main，页面已请求刷新发布状态。`
        : result.projection_refresh?.state === 'queued' || result.projection_refresh?.state === 'running'
          ? `验收已通过，正式发布处理中${result.issue ? `（任务 #${result.issue}）` : ''}。当前候选版本为 v${confirm.version}。`
          : `验收已通过${result.issue ? `（任务 #${result.issue}）` : ''}；状态刷新未能启动，请使用“刷新”重新读取。当前候选版本为 v${confirm.version}。`)
      setConfirm(null)
    } catch (error) {
      setAcceptError(error instanceof Error ? error.message : '验收提交失败，请重试')
    } finally {
      setAccepting(false)
    }
  }
  function acceptanceAction() {
    if (!acceptance?.enabled) return null
    if (submittedForRunningSha) return <Button size="small" disabled>验收通过 · 发布处理中</Button>
    if (acceptance.state === 'rejected') return <Tag color="error">验收不通过 · 待修复</Tag>
    if (acceptance.state === 'published') return <Button size="small" disabled>验收通过 · 已发布 main</Button>
    if (acceptance.state === 'blocked') return <Tag color="error">发布受阻，请查看验收任务</Tag>
    if (acceptedSha === data?.running_sha) return <Button size="small" disabled>验收通过 · 发布处理中</Button>
    if (acceptance.state === 'queued') return <Button size="small" disabled>验收通过 · 发布处理中</Button>
    if (acceptance.state === 'unknown') return <Tag color="warning">发布状态待刷新</Tag>
    if (!canAccept) return <Button size="small" disabled title={acceptance.reason || '候选未就绪'}>验收通过</Button>
    return <Button size="small" type="primary" onClick={requestAcceptance} disabled={accepting || loading} aria-haspopup="dialog" title="打开验收确认；需在确认窗口再次提交">验收通过</Button>
  }
  const [releaseFilter,setReleaseFilter]=useState('all')
  const [selectedKey,setSelectedKey]=useState<string|null>(null)
  const evidence = releaseEvidence(data)
  const rows = releaseListRows(data)
  const selectedRow = rows.find(row=>row.key===selectedKey)
  const selected = selectedRow?.note
  const visibleReleases = rows.filter(row=>(releaseFilter==='all'||row.state===releaseFilter)&&[row.version,row.title,row.sha,row.state,row.note?.summary,row.update?.number,row.update?.body,...(row.note?.changes??[])].some(value=>String(value??'').toLowerCase().includes(releaseQuery.trim().toLowerCase())))
  const stateLabels:Record<string,string>={current:'当前运行',candidate:'待部署候选',published:'正式版本',deployed:'历史部署',failed:'部署失败',history:'历史版本'}
  const statusTag=(row:ReleaseListRow)=>row.current&&acceptance?.enabled?<Tag color={acceptance.state==='rejected'||acceptance.state==='blocked'?'error':acceptance.state==='published'||acceptance.decision==='accepted'?'success':'warning'}>{acceptance.state==='published'?'验收通过 · 已发布 main':acceptance.decision==='accepted'&&acceptance.state==='blocked'?'验收已通过 · 发布受阻':acceptance.decision==='accepted'?'验收已通过 · 发布处理中':acceptance.state==='queued'||acceptedSha===data?.running_sha?'验收已提交':acceptance.state==='rejected'?'验收不通过':acceptance.state==='blocked'?'发布受阻':acceptance.is_published?'已发布 · 待补验收':canAccept?'待验收':'待核验'}</Tag>:row.update?.acceptance_decision==='accepted'?<Tag color="success">验收通过</Tag>:row.update?.acceptance_decision==='rejected'?<Tag color="error">验收不通过</Tag>:<Tag>{row.state==='published'?'已发布 · 验收未核实':row.note?'历史说明 · 非验收记录':'未取得验收记录'}</Tag>
  return <Flex vertical gap={10}>
    <Flex align="center" justify="space-between"><Typography.Title level={3} style={{margin:0}}>更新记录</Typography.Title><Button onClick={onRefresh} loading={loading}>刷新</Button></Flex>
    {data?.stale && <Alert type="warning" showIcon message="发布与部署投影同步异常，以下保留最近有效数据；验收已禁用。" description={data.sync_status?.sanitized_error ? `原因：${data.sync_status.sanitized_error}` : undefined} />}
    {data?.sync_status?.last_success_at && <Typography.Text type="secondary">发布数据最近成功同步：{new Date(data.sync_status.last_success_at).toLocaleString('zh-CN',{hour12:false})}{data.stale && data.sync_status.last_attempt_at ? ` · 最近尝试 ${new Date(data.sync_status.last_attempt_at).toLocaleString('zh-CN',{hour12:false})}` : ''}</Typography.Text>}
    <div style={{display:'grid',gridTemplateColumns:'repeat(auto-fit,minmax(min(230px,100%),1fr))',gap:8}}>
      <Card size="small"><Typography.Text type="secondary">当前运行版本</Typography.Text><Flex align="center" gap={8}><Typography.Title level={4} style={{margin:'4px 0'}}>v{data?.version??'未记录'}</Typography.Title><Tag color="blue">运行 SHA</Tag></Flex><Typography.Text code copyable={evidence.running!=='未记录'}>{evidence.running}</Typography.Text></Card>
      <Card size="small"><Typography.Text type="secondary">Main 正式发布</Typography.Text><Typography.Title level={4} style={{margin:'4px 0'}}>{evidence.main===evidence.running&&data?'v'+data.version:data?.versions_by_sha?.[evidence.main]?'v'+data.versions_by_sha[evidence.main]:'正式 SHA'}</Typography.Title><Typography.Text code copyable={evidence.main!=='未记录'}>{evidence.main}</Typography.Text></Card>
    </div>
    {gateWarning&&<Alert type="warning" showIcon message={'当前页面暂不可验收：'+(acceptance?.reason||'正在核对运行候选，请刷新')} />}
    {acceptError&&<Alert type="error" showIcon message={acceptError} />}
    {acceptSuccess&&<Alert type="success" showIcon message={acceptSuccess} />}
    {data?.acceptance?.enabled && <FeatureInventory data={data} />}
    <Modal title="提交验收不通过" open={rejectTarget!==null} onCancel={()=>{if(!rejecting)setRejectTarget(null)}} confirmLoading={rejecting} okText="提交不通过" cancelText="取消"
      okButtonProps={{danger:true,disabled:!canReject||reason.trim().length<5}} onOk={async()=>{
        if(!data||!canReject||rejecting||!rejectTarget||data.running_sha!==rejectTarget.sha||data.version!==rejectTarget.version){setRejectError('候选已变化，请重新打开验收窗口');return}
        setRejecting(true);setRejectError('')
        try{await onReject(rejectTarget.sha,rejectTarget.version,reason,[]);setRejectTarget(null);setReason('')}
        catch(e){setRejectError(e instanceof Error?e.message:'提交失败')}
        finally{setRejecting(false)}
      }}>
      <Space direction="vertical" style={{width:'100%'}}>
        <Typography.Text>v{rejectTarget?.version} · {rejectTarget?.sha}</Typography.Text>
        <Input.TextArea rows={5} maxLength={2000} showCount value={reason} onChange={e=>setReason(e.target.value)} placeholder="必填：描述验收失败原因"/>
        {rejectError&&<Alert type="error" message={rejectError}/>}
      </Space>
    </Modal>
    <Modal title={acceptance?.is_published ? "补录功能验收" : "确认验收并正式发布"} open={confirm !== null} onCancel={() => { if (!accepting) setConfirm(null) }} onOk={() => void confirmAcceptance()} okText={acceptance?.is_published ? "确认验收通过" : "验收通过，提交发布"} cancelText="取消" confirmLoading={accepting} okButtonProps={{ disabled: !canAccept || loading || accepting }} closable={!accepting} maskClosable={!accepting} cancelButtonProps={{ disabled: accepting }}>
      {accepting && <Alert type="info" showIcon message="正在提交验收并刷新发布状态…" />}
      <Typography.Paragraph>{acceptance?.is_published ? "确认已体验当前正式运行版本，仅补录功能验收，不重复发布。" : "确认已体验以下候选版本，授权将该版本发布至正式 main 分支。系统会再次核验测试结果和分支 SHA。"}</Typography.Paragraph>
      <Typography.Paragraph strong>v{confirm?.version}</Typography.Paragraph>
      <Typography.Paragraph code style={{ overflowWrap: 'anywhere' }}>{confirm?.sha}</Typography.Paragraph>
      {data && confirm && <FeatureInventory data={data} />}
      {acceptError && <Alert type="error" showIcon message={acceptError} />}
    </Modal>
    <Card size="small" title="版本与部署列表">
      <Space wrap style={{marginBottom:8}}><Input.Search allowClear value={releaseQuery} onChange={event=>setReleaseQuery(event.target.value)} placeholder="搜索版本、标题、SHA" style={{width:280,maxWidth:'100%'}}/><Select value={releaseFilter} onChange={setReleaseFilter} options={[{value:'all',label:'全部状态'},...Object.entries(stateLabels).map(([value,label])=>({value,label}))]}/><Typography.Text type="secondary">{visibleReleases.length} / {rows.length} 条</Typography.Text></Space>
      <Table<ReleaseListRow> size="small" rowKey="key" loading={loading} dataSource={visibleReleases} scroll={{x:1050}} pagination={{pageSize:20,showSizeChanger:true,pageSizeOptions:[10,20,50]}} columns={[
        {title:'版本',width:100,render:(_,row)=>row.version?'v'+row.version:'未记录'},
        {title:'更新内容',dataIndex:'title',width:260,ellipsis:true},
        {title:'SHA',width:125,render:(_,row)=>row.sha?<Typography.Text code title={row.sha}>{row.sha.slice(0,10)}</Typography.Text>:'—'},
        {title:'部署时间',width:165,render:(_,row)=>row.at?new Date(row.at).toLocaleString('zh-CN',{hour12:false}):'未记录'},
        {title:'验收状态',width:160,render:(_,row)=>statusTag(row)},
        {title:'发布状态',width:120,render:(_,row)=><Tag color={row.state==='failed'?'error':row.state==='published'?'success':row.current?'blue':'default'}>{stateLabels[row.state]}</Tag>},
        {title:'操作',width:255,render:(_,row)=><Space wrap size={4}>{row.current&&<>{acceptanceAction()}{showRejectAction&&<Button size="small" danger disabled={!canReject||loading||rejecting||accepting} onClick={()=>{setRejectError('');setRejectTarget(data?{sha:data.running_sha,version:data.version}:null)}}>验收不通过</Button>}</>}<Button type="link" size="small" onClick={()=>setSelectedKey(row.key)}>详情</Button></Space>},
      ]}/>
    </Card>
    <Drawer title={selectedRow?.title??'版本详情'} width="min(460px,100vw)" open={selectedKey!==null} onClose={()=>setSelectedKey(null)}>
      {selectedRow&&<Flex vertical gap={10}>
        <Descriptions bordered size="small" column={1} items={[
          {key:'version',label:'版本',children:selectedRow.version??'未记录'},
          {key:'sha',label:'完整 SHA',children:selectedRow.sha?<Typography.Text copyable>{selectedRow.sha}</Typography.Text>:'未记录'},
          {key:'state',label:'发布状态',children:stateLabels[selectedRow.state]},
          {key:'acceptance',label:'验收状态',children:statusTag(selectedRow)},
          {key:'date',label:'部署时间',children:selectedRow.at?new Date(selectedRow.at).toLocaleString():'未记录'},
        ]}/>
        {selectedRow.current&&acceptance?.reason&&<Alert showIcon type="warning" message={acceptance.reason}/>}
        {selectedRow.current&&acceptance?.issue&&(safeReference(acceptance.issue_url)
          ? <Typography.Link href={safeReference(acceptance.issue_url)} target="_blank" rel="noreferrer">查看验收或修复任务 #{acceptance.issue}</Typography.Link>
          : <Typography.Text>验收任务 #{acceptance.issue}</Typography.Text>)}
        {selectedRow.sha&&data?.candidate_mode&&<><Card size="small" title="本次提交更新内容">
          {selectedRow.update?<Flex vertical gap={8}><Typography.Text strong>PR #{selectedRow.update.number} · {selectedRow.update.title}</Typography.Text>{selectedRow.update.body?<Typography.Paragraph style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere',margin:0}}>{selectedRow.update.body}</Typography.Paragraph>:<Typography.Text type="secondary">未取得该提交的 PR 详细说明。</Typography.Text>}<Typography.Link href={safeReference(selectedRow.update.url)} target="_blank" rel="noreferrer">查看本次 PR</Typography.Link></Flex>:<Typography.Text type="secondary">当前 SHA 的 PR 说明尚未取得，不引用其他版本的历史说明。</Typography.Text>}
        </Card><Card size="small" title="本次测试与验收">
          <Descriptions size="small" column={1} items={[{key:'test',label:'测试记录',children:selectedRow.update?.test_state==='success'?<Tag color="success">已报告通过</Tag>:selectedRow.update?.test_state==='failure'?<Tag color="error">失败</Tag>:'尚无匹配记录'},{key:'deployment',label:'本机部署',children:(data.deployments??[]).some(e=>e.sha===selectedRow.sha&&['update_ok','install_ok'].includes(e.code))?'本机健康检查通过':'未取得部署成功记录'}]}/>
          <Typography.Paragraph style={{margin:'8px 0 0'}}>请按本次 PR 的实际改动逐项验收。测试记录仅供查看，正式验收仍重新核验候选证据。</Typography.Paragraph>
        </Card></>}
        {selected&&<><Card size="small" title="版本历史说明"><Typography.Paragraph>{selected.summary}</Typography.Paragraph><List size="small" dataSource={selected.changes??[]} renderItem={change=><List.Item>{change}</List.Item>}/></Card><Card size="small" title="测试与验收说明">{selected.validation_steps?.length?<ol>{selected.validation_steps.map((step,i)=><li key={i}>{step}</li>)}</ol>:null}<Typography.Paragraph>{selected.validation_note||selected.validation||'暂无验收说明'}</Typography.Paragraph>{safeReference(selected.reference_url)&&<Typography.Link href={safeReference(selected.reference_url)} target="_blank" rel="noreferrer">{safeReference(selected.reference_url)?.startsWith('https://github.com/') ? '查看代码平台记录' : '查看代码平台记录'}</Typography.Link>}</Card></>}
        {selectedRow.sha&&<Card size="small" title="关联部署记录"><OperationTable records={(data?.deployments??[]).filter(row=>row.sha===selectedRow.sha)} loading={loading} onDetails={setDeployment}/></Card>}
      </Flex>}
    </Drawer>
    <Drawer title="发布详情" width="min(460px,100vw)" open={deployment !== null} onClose={() => setDeployment(null)}>
      {deployment && <Descriptions bordered column={1} size="small" items={[
        { key: 'at', label: '运行时间', children: new Date(deployment.at).toLocaleString('zh-CN', { hour12: false }) },
        { key: 'result', label: '发布事件', children: <Tag color={deployment.code.endsWith('_ok') ? 'success' : 'warning'}>{labels[deployment.code] ?? deployment.code}</Tag> },
        { key: 'sha', label: '完整提交 SHA', children: <Typography.Text copyable style={{ overflowWrap: 'anywhere' }}>{deployment.sha}</Typography.Text> },
        { key: 'running', label: '是否当前运行', children: data?.running_sha && data.running_sha !== 'unknown' ? (data.running_sha === deployment.sha ? 'SHA 一致' : 'SHA 不一致') : '未确认' },
      ]} />}
    </Drawer>
  </Flex>
}

export function diagnosticCategory(code: string) {
  if (/^feedback_/.test(code)) return 'Gitea / 反馈'
  if (/test|build|compile/.test(code)) return '测试与构建'
  if (/rollback|restart|update_|install_/.test(code)) return '部署与恢复'
  if (/schema|startup|frontend/.test(code)) return '运行环境'
  return '其他'
}

export function diagnosticSeverity(code: string) {
  if (/failed|failure|error|missing|interrupted|mismatch/.test(code)) return 'error'
  if (/blocked|held|locked|rollback$|retry|unacknowledged/.test(code)) return 'warning'
  return /_ok$/.test(code) ? 'success' : 'info'
}

export function SystemLogPage({ data, loading, onRefresh, onOpenTasks }: RefreshProps & { data: SystemLogs | null; onOpenTasks:()=>void }) {
  const [query,setQuery] = useState('')
  const [category,setCategory] = useState('all')
  const [severity,setSeverity] = useState('error')
  const [selected,setSelected] = useState<Operation | null>(null)
  const events = data?.events ?? []
  const filtered = events.filter(row =>
    (category === 'all' || diagnosticCategory(row.code) === category) &&
    (severity === 'all' || diagnosticSeverity(row.code) === severity) &&
    [row.code, labels[row.code], row.sha, row.at, row.detail].some(value => String(value ?? '').toLowerCase().includes(query.trim().toLowerCase()))
  )
  const counts = [
    ['已读取事件', events.length],
    ['失败事件', events.filter(row => diagnosticSeverity(row.code) === 'error').length],
    ['警告事件', events.filter(row => diagnosticSeverity(row.code) === 'warning').length],
    ['成功事件', events.filter(row => diagnosticSeverity(row.code) === 'success').length],
  ] as const
  const related = selected ? events.filter(row => row.sha === selected.sha && row !== selected && diagnosticSeverity(row.code) === 'error') : []
  return <Flex vertical gap="middle">
    <div><Typography.Title level={3} style={{margin:'0 0 4px'}}>运行诊断</Typography.Title><Typography.Text type="secondary">查看真实系统事件、错误原因及关联提交。</Typography.Text></div>
    <div style={{display:'grid',gridTemplateColumns:'repeat(auto-fit,minmax(min(150px,100%),1fr))',gap:12}}>
      {counts.map(([title,count]) => <Card key={title} size="small"><Typography.Text type="secondary">{title}</Typography.Text><Typography.Title level={3} style={{margin:'8px 0 0'}}>{data ? count : '未记录'}</Typography.Title></Card>)}
    </div>
    <Alert showIcon type="info" message="统计范围仅为接口返回的最近系统事件，不代表全量故障、实时服务健康或未解决阻塞数量。" />
    <IntegrationDiagnostics data={data?.integration}/>
    <PreviewAttemptDiagnostics data={data?.preview_attempts} onOpenTasks={onOpenTasks} onRefresh={onRefresh} loading={loading}/>
    <Card title="系统事件" extra={<Button onClick={onRefresh} loading={loading}>刷新</Button>}>
      <Space wrap style={{marginBottom:12}}>
        <Input.Search allowClear value={query} onChange={event=>setQuery(event.target.value)} placeholder="搜索事件、原因、SHA" style={{width:'min(260px,100%)'}} />
        <Select value={category} onChange={setCategory} style={{minWidth:140}} options={['all','Gitea / 反馈','测试与构建','部署与恢复','运行环境','其他'].map(value=>({value,label:value==='all'?'全部类别':value}))}/>
        <Select value={severity} onChange={setSeverity} style={{minWidth:120}} options={[{value:'all',label:'全部级别'},{value:'error',label:'失败'},{value:'warning',label:'警告'},{value:'success',label:'成功'},{value:'info',label:'信息'}]}/>
        <Typography.Text type="secondary">{filtered.length} / {events.length} 条</Typography.Text>
      </Space>
      <OperationTable records={filtered} loading={loading} onDetails={setSelected}/>
    </Card>
    <Drawer title="系统事件详情" width="min(460px,100vw)" open={selected!==null} onClose={()=>setSelected(null)}>
      {selected && <Descriptions bordered size="small" column={1} items={[
        {key:'at',label:'事件时间',children:selected.at},
        {key:'category',label:'分类',children:diagnosticCategory(selected.code)},
        {key:'code',label:'事件代码',children:<Typography.Text code copyable>{selected.code}</Typography.Text>},
        {key:'label',label:'事件说明',children:labels[selected.code]??'未分类事件'},
        {key:'sha',label:'关联 SHA',children:<Typography.Text copyable style={{overflowWrap:'anywhere'}}>{selected.sha || '未记录'}</Typography.Text>},
        {key:'detail',label:'接口返回详情',children:<Typography.Text style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere'}}>{selected.detail || '未记录'}</Typography.Text>},
      ]}/>}
      {related.length > 0 && <Card size="small" title="同一提交的相关失败" style={{marginTop:12}}><List size="small" dataSource={related} renderItem={row=><List.Item><Space direction="vertical" size={2}><Typography.Text>{new Date(row.at).toLocaleString()} · {labels[row.code] ?? row.code}</Typography.Text>{diagnosticExplanation(row)}</Space></List.Item>}/></Card>}
    </Drawer>
  </Flex>
}
