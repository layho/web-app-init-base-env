import { useEffect, useRef, useState } from 'react'
import type { PointerEvent as ReactPointerEvent } from 'react'
import { defaultWidths, minimumWidths, maximumWidth, widthsKey, expandedKey, clampWidth, parseWidths, parseExpanded, versionLabel, compareVersions, candidateKey, taskIdentity, visibleTreeExpansion, rowTestState, mergeVisibleExpansion } from './task-tree-view'
import { receiptPresentation, historicalPassLabel } from './macciReceiptView'
import type { ReceiptDiagnostic, PreviousPass } from './macciReceiptView'
import { AppstoreOutlined, UnorderedListOutlined, ReloadOutlined, UserOutlined, BranchesOutlined, ClockCircleOutlined, RightOutlined, PlusOutlined, ExclamationCircleOutlined, ThunderboltOutlined, MoreOutlined } from '@ant-design/icons'
import './task-board.css'
import { Alert, Button, Card, Descriptions, Drawer, Empty, Flex, Modal, Popover, Select, Input, Space, Table, Tag, Typography } from 'antd'

type LinkedPR = {number: number; head?:string|null; base?:string|null; delivery_state?: string; title?: string; url?: string; owner?: string; test?: {state?: string; started_at?: string; finished_at?: string; phase?: string}; merge_state?: string; merged_at?: string | null; merge_sha?: string | null; deployment?: {state?: string; at?: string | null}; conflict?: {blocked?: boolean}; delivered_preview?: boolean; published_in_main?: boolean}
type DevelopmentTask = {
  owner?: string
  issue_state?: string
  origin?: string
  github_actor?: string
  claimed_at?: string
  development_started_at?: string
  pr_numbers?: number[]
  prs?: LinkedPR[]
  key?: string
  source?: 'issue' | 'pr'
  pr_number?: number | null
  delivery_status?: string
  test_state?: string | null
  test_failures?: {number:number; head?:string; phase?:string; at?:string}[]
  historical_test_failures?: {number:number; head?:string; phase?:string; at?:string}[]
  merge_state?: string | null
  delivery_state?: string | null
  deployment_state?: string | null
  delivered_preview?: boolean
  published_in_main?: boolean
  number: number
  title: string
  url: string
  status: string
  completed_steps: number
  total_steps: number
  updated_at: string | null
  note: string
  unclaimed_reason?: string | null
}

type PRRecord = { head_branch?: string | null; base_branch?: string | null; number: number; title: string; url: string; head: string; base: string | null; delivered_preview?: boolean; published_in_main?: boolean; test: {state: string; previous_pass?: PreviousPass|null; receipt_diagnostic?: ReceiptDiagnostic; started_at?: string; finished_at?: string; duration_seconds?: number | null; phase?: string; tested_merge?: string | null; progress?: {phase:string;heartbeat_at:string;heartbeat_stale:boolean;elapsed_seconds:number}|null; failure_report?: {run_id:string; failures:{file:string;category:string;test?:string;line?:number;column?:number}[]}|null}; head_status?: {state: string; at: string | null}; log?: {pytest: Record<string, number> | null; phase: string} | null; merge_state: string; merge_blocked?: boolean; mergeability?: string; conflict?: {blocked: boolean; base_sha: string; candidate_files: string[]; file_scope: string; reason: string | null}; merged_at: string | null; merge_sha: string | null; deployment: {state: string; at: string | null} }
type PRTracking = { active_synced_at?: string; history_synced_at?: string|null; running_sha?: string | null; synced_at: string | null; stale: boolean; prs: PRRecord[]; repository?: string; branch?: string; can_release_draft?: boolean; manual_actions_available?: boolean }
export type TaskSummary = {counts:{tasks:number;active:number;review:number;done:number;blocked:number};versions:string[];owners:string[];urgencies:string[]}
export type TaskSnapshot = { github_retry_at?: number | null; issue_poll?: {provider: string; interval_seconds: number; last_polled_at: string | null; next_trigger: string} | null; active_refresh_status?: {state:string;reason?:string;updated_at?:string;first_failed_at?:string;last_success_at?:string|null}; refresh_status?: {state: string; token_health_checked_at?: string | null; phase?: string; requests?: number; elapsed_seconds?: number; reason?: string; token_health?: Record<string, {state:string; reason?:string; login?:string; permission?:string; remaining?:number; limit?:number; permissions?:Record<string,boolean>; elapsed_seconds?:number}>}; sync_status?: {state:string;stale:boolean;last_attempt_at?:string|null;last_success_at?:string|null;sanitized_error?:string|null}; synced_at: string | null; stale: boolean; tasks: DevelopmentTask[]; pr_tracking?: PRTracking; generation?:string; total_tasks?:number; offset?:number; page_limit?:number; next_offset?:number; has_more?:boolean; page_order?:string; task_summary?:TaskSummary }
const unclaimedLabels: Record<string, string> = {
  not_queued: '尚未进入领取队列', awaiting_claim: '等待执行实例领取',
  dependency_wait: '等待前置任务', conflict_wait: '等待无冲突的执行顺序',
  parallel_disabled: '并行执行已关闭', scheduler_parallel_limit: '已达并行任务上限',
  host_capacity: '宿主并发已满', account_capacity: '账户并发已满',
  priority_wait: '等待更高优先级实例', account_cooldown: '账户额度冷却',
  agent_has_active_or_unfenced_execution: '实例已有执行中任务',
}
function taskOwner(task: DevelopmentTask) {
  const name = task.owner || '未指定'
  if (!task.unclaimed_reason) return name
  return <span>{name}<br/><Typography.Text type="secondary">{unclaimedLabels[task.unclaimed_reason] ?? task.unclaimed_reason}</Typography.Text></span>
}

export function taskCategory(t: DevelopmentTask) {
    const stage=t.delivery_status ?? ''
    if (t.status === '已关闭' || (t.source === 'pr' && t.merge_state === 'closed')) return 'closed'
    if (t.published_in_main === true) return 'done'
    if (t.delivered_preview === true) return 'review'
    if (t.status === '已完成' || (t.source==='pr' && stage === '用户验收通过 · 已正式发布')) return 'done'
    if (t.test_failures?.length || t.status === '受阻' || /冲突|失败|不通过/.test(stage)) return 'blocked'
    if (/待验收确认|待正式发布/.test(stage) || (t.status==='待验收' && t.merge_state==='merged' && t.deployment_state==='running')) return 'review'
    if (stage === '关联代码已正式发布 · 需求待结项') return 'review'
    if (t.merge_state === 'merged') return 'review'
    if (t.test_state === 'pending' || t.prs?.some(p=>p.test?.state==='pending' && p.merge_state!=='closed' && p.merge_state!=='merged')) return 'testing'
    if (t.merge_state === 'open' || t.merge_state === 'draft' || t.status === '开发中') return 'active'
    return 'todo'
}

export function workbenchMetrics(snapshot: TaskSnapshot | null) {
  if (!snapshot || !snapshot.synced_at) return null
  const counts = {tasks: 0, active: 0, review: 0, done: 0, blocked: 0}
  for (const task of snapshot.tasks) {
    const stage = taskCategory(task)
    if (stage === 'closed') continue
    counts.tasks++
    if (stage === 'testing' || stage === 'active' || stage === 'todo') counts.active++
    else if (stage === 'review' || stage === 'done' || stage === 'blocked') counts[stage]++
  }
  return counts
}

// Same visible counters for the overview and task workspace; no inferred release status.
export function workspaceDisplayMetrics(snapshot:TaskSnapshot|null){
  if(!snapshot?.synced_at)return null
  if(snapshot.task_summary?.counts)return snapshot.task_summary.counts
  const result={tasks:snapshot.tasks.length,active:0,review:0,done:0,blocked:0}
  for(const task of snapshot.tasks){const stage=taskCategory(task);if(stage==='active'||stage==='testing')result.active++;else if(stage==='review'||stage==='done'||stage==='blocked')result[stage]++}
  return result
}

const statusColors: Record<string, string> = {
  开发中: 'processing',
  未记录开发状态: 'default',
  待验收: 'blue',
  受阻: 'error',
  已完成: 'success',
}

function formatDate(value: string | null) {
  return value ? new Date(value).toLocaleString('zh-CN', { hour12: false }) : '—'
}

const ciLabels: Record<string, string> = { success: '通过', pending: '测试中', failure: '失败', error: '失效 / 异常', unknown: '待测试 / 未记录' }
const mergeLabels: Record<string, string> = { merged: '已合并', draft: '草稿 · 开发未完成', open: '待合并', closed: '已关闭' }
const deployLabels: Record<string, string> = { running: '当前运行', deployed: '曾成功部署', failed: '部署失败 / 回退', unverified: '无部署证据', not_merged: '尚未合并' }
const deliveryLabels: Record<string,string> = {published:'已正式发布',delivered_preview:'已交付 · 预览已包含',awaiting_main:'验收通过 · 待发布',awaiting_acceptance:'已部署 · 待验收',awaiting_deploy:'已合并 · 待部署确认',failed:'部署异常',rejected:'验收不通过',not_merged:'待合并',closed:'已关闭',not_started:'未开始',running:'当前运行',deployed:'已部署',mixed:'部分已发布',unverified:'无交付证据'}
function deliveryTag(state?:string|null) {
  const key=state??'unverified'
  return <Tag color={['published','running','deployed'].includes(key)?'success':key==='delivered_preview'?'success':['failed','rejected'].includes(key)?'error':['awaiting_main','awaiting_acceptance','awaiting_deploy'].includes(key)?'processing':'default'} style={{whiteSpace:'normal'}}>{deliveryLabels[key]??deployLabels[key]??'无交付证据'}</Tag>
}
const phaseLabels: Record<string, string> = { pending: '正在测试', passed: '后端测试、编译及前端构建通过', 'setup-failed': '环境准备失败', 'fetch-failed': '候选代码拉取失败', 'context-failed': '构建上下文失败', 'dependencies-failed': '依赖安装 / 镜像构建失败', 'pytest-failed': '后端测试失败', 'compile-failed': 'Python 编译失败', 'frontend-failed': '前端构建失败', 'test-failed': '容器测试失败', 'ref-changed': '分支已变更，回执无效' }
const progressLabels: Record<string,string>={setup:'准备环境',fetch:'拉取精确候选',context:'准备构建上下文',dependencies:'依赖安装 / 镜像构建',test:'隔离容器测试及构建',cleanup:'清理测试环境'}
function duration(seconds?: number | null) { return seconds == null ? '未记录' : seconds < 60 ? seconds + '秒' : Math.floor(seconds / 60) + '分' + seconds % 60 + '秒' }
function passRate(row: PRRecord) {
  const c = row.log?.pytest
  if (!c) return '未记录'
  const p = c.passed ?? 0
  const n = p + (c.failed ?? 0) + (c.error ?? 0) + (c.errors ?? 0) + (c.xpassed ?? 0)
  return n > 0 ? (100 * p / n).toFixed(1) + '%' : '未记录'
}
function ciTag(state: string) { return <Tag color={state === 'success' ? 'success' : state === 'pending' ? 'processing' : state === 'failure' || state === 'error' ? 'error' : 'default'}>{ciLabels[state] ?? '未记录'}</Tag> }
// Case-insensitive partial match across explicitly selected fields.
// Whitespace-separated terms may match different fields; #128 matches 128.
function matchesSearch(query:string, fields:unknown[]) {
  const normalize=(v:unknown)=>String(v??'').normalize('NFKC').toLowerCase().replace(/#/g,'')
  const haystack=fields.map(normalize).join(' ')
  return normalize(query).trim().split(/\s+/).filter(Boolean).every(term=>haystack.includes(term))
}
function receiptStatus(row: PRRecord, stale: boolean) {
  const active = row.merge_state === 'open' || row.merge_state === 'draft'
  if(row.published_in_main)return <Tag color="success" style={{whiteSpace:'normal'}}>已正式发布</Tag>
  if(row.delivered_preview)return <Tag color="success" style={{whiteSpace:'normal'}} title="交付时精确候选已通过 CI；PR 保留 open 作为交付证据">交付时已通过</Tag>
  if(stale)return <Tag color="warning" style={{whiteSpace:'normal'}}>历史记录 · {ciLabels[row.test.state]??'未记录'}</Tag>
  const detail = receiptPresentation(row.test.receipt_diagnostic, stale)
  const previous = row.test.previous_pass
  const historical = historicalPassLabel(previous, row.test.state, stale)
  if (active && previous && historical)
    return <Tag color="warning" style={{whiteSpace:'normal'}} title={'曾通过 '+previous.finished_at+' · base '+previous.base+' · merge '+previous.merge}>{historical}</Tag>
  if (active && row.test.state === 'success' && !detail.matched)
    return <Tag color="warning" title={detail.hint}>成功信号 · {detail.label}</Tag>
  if (active && !stale && ['failure','error'].includes(row.test.state) && row.test.failure_report)
    return <Tag color="error" style={{whiteSpace:'normal'}}>测试回执已发 · 等待修复</Tag>
  return ciTag(row.test.state)
}
type FailureDetail = {delivery:'delivered'|'queued'|'missing'|'unavailable';report?:PRRecord['test']['failure_report'];log?:{lines:string[];source:string;filtered:boolean}|null}
type FailureApi = {detail:(number:number,head:string,base:string,signal:AbortSignal)=>Promise<FailureDetail>;retry:(number:number,head:string,base:string)=>Promise<{state:string}>}

function FailureReceiptPanel({row,stale,api,onRefresh}:{row:PRRecord;stale:boolean;api:FailureApi;onRefresh:()=>void}) {
  const ref=useRef(api);ref.current=api
  const [detail,setDetail]=useState<FailureDetail|null>(null)
  const [error,setError]=useState('')
  const [loading,setLoading]=useState(false)
  const [revision,setRevision]=useState(0)
  const base=row.base
  const report=row.test.failure_report
  const eligible=!stale&&!!base&&['open','draft'].includes(row.merge_state)&&['failure','error'].includes(row.test.state)
  useEffect(()=>{
    setDetail(null);setError('')
    if(!eligible||!base){setLoading(false);return}
    const controller=new AbortController();setLoading(true)
    ref.current.detail(row.number,row.head,base,controller.signal).then(value=>{if(!controller.signal.aborted)setDetail(value)}).catch(e=>{if(!controller.signal.aborted)setError(e instanceof Error?e.message:'读取失败日志失败')}).finally(()=>{if(!controller.signal.aborted)setLoading(false)})
    return()=>controller.abort()
  },[eligible,row.number,row.head,base,row.test.finished_at,report?.run_id,revision])
  const actual=detail?.report??report
  const status=actual?'回执已发 · 等待修复':detail?.delivery==='queued'?'旧测试队列仍在，不再补发':detail?.delivery==='missing'?'未找到待发送回执':detail?.delivery==='unavailable'?'回执队列不可读取':'回执尚未核实'
  return <Card size="small" title="失败日志与回执" extra={<Button size="small" loading={loading} onClick={()=>{setRevision(n=>n+1);onRefresh()}}>刷新</Button>}>
    <Flex vertical gap={8}>
      <Tag color={actual?'blue':'warning'}>{stale?'快照过期 · '+status:status}</Tag>
      {error&&<Alert type="error" showIcon message={error}/>}
      <Typography.Text type="secondary">测试状态由 Gitea Actions 的 delivery-ci/exact-candidate 写入，不再由部署回执服务补发。下方只展示已匹配的失败诊断。部署失败的补发由部署回执服务自动重试。</Typography.Text>
      {actual&&<><Typography.Text type="secondary">运行 ID：{actual.run_id}</Typography.Text>{actual.failures.map((item,i)=><Typography.Text key={i} code>{item.file}{item.line?':'+item.line+':'+item.column:''}{item.test?'::'+item.test:''} · {item.category}</Typography.Text>)}</>}
      {detail?.log?.lines.length?<pre style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere',maxHeight:320,overflow:'auto',margin:0}}>{detail.log.lines.join('\n')}</pre>:<Typography.Text type="secondary">{loading?'正在读取本次失败日志…':'未取得可核实的本次本机失败日志。'}</Typography.Text>}
      <Typography.Text type="secondary">只显示匹配当前测试的安全诊断字段（文件、行号、异常类别、有限断言与编译错误）；不展示凭据或任意原始文本。</Typography.Text>
    </Flex>
  </Card>
}

function PRTrackingPage({data, tasks, onRefresh, cooling, onReleaseDraft, onRequestRepair, failureApi, selectedNumber, setSelectedNumber}: {failureApi:FailureApi;data: PRTracking; tasks: DevelopmentTask[]; onRefresh: () => void; cooling: boolean; onReleaseDraft: (number: number, head: string) => Promise<void>; onRequestRepair: (number: number, head: string, base: string) => Promise<{url: string; created: boolean}>; selectedNumber:number|null; setSelectedNumber:(number:number|null)=>void}) {
  const [prSearch,setPrSearch]=useState('')
  const visiblePRs=[...data.prs].filter(p=>matchesSearch(prSearch,[p.number,p.title,p.head,p.base,p.merge_sha,p.head_branch,p.base_branch,ciLabels[p.test.state],phaseLabels[p.test.phase??''],mergeLabels[p.merge_state],deployLabels[p.deployment.state],...tasks.filter(t=>t.pr_numbers?.includes(p.number)).flatMap(t=>[t.number,t.title,t.owner])])).sort((a,b)=>Number(['open','draft'].includes(b.merge_state))-Number(['open','draft'].includes(a.merge_state))||b.number-a.number)
  const [repairNumber, setRepairNumber] = useState<number | null>(null)
  const [repairing, setRepairing] = useState(false)
  const [repairError, setRepairError] = useState<string | null>(null)
  const [repairIssueUrl, setRepairIssueUrl] = useState<string | null>(null)
  const [releaseNumber, setReleaseNumber] = useState<number | null>(null)
  const [releasing, setReleasing] = useState(false)
  const [releaseError, setReleaseError] = useState<string | null>(null)
  const [releasedNumbers, setReleasedNumbers] = useState<number[]>([])
  const selected = data.prs.find(row => row.number === selectedNumber)
  const repairPR = data.prs.find(row => row.number === repairNumber)
  async function createRepairTask() {
    if (!repairPR?.conflict?.blocked || !repairPR.conflict.base_sha || data.stale || repairing) return
    setRepairing(true)
    setRepairError(null)
    try {
      const result = await onRequestRepair(repairPR.number, repairPR.head, repairPR.conflict.base_sha)
      setRepairIssueUrl(result.url)
    } catch(error) {
      setRepairError(error instanceof Error ? error.message : '创建冲突修复任务失败')
    } finally { setRepairing(false) }
  }
  const proposed = data.prs.find(row => row.number === releaseNumber)
  async function approveDraft() {
    if (!proposed || releasing || data.stale || proposed.merge_state !== 'draft') return
    setReleasing(true)
    setReleaseError(null)
    try {
      await onReleaseDraft(proposed.number, proposed.head)
      setReleasedNumbers(items => [...items, proposed.number])
      setReleaseNumber(null)
    } catch (error) {
      setReleaseError(error instanceof Error ? error.message : '解除 Draft 失败')
    } finally {
      setReleasing(false)
    }
  }
  return <Flex vertical gap="middle">
    <Space wrap><Input.Search allowClear value={prSearch} onChange={e=>setPrSearch(e.target.value)} placeholder="定位 PR、任务、SHA 或测试状态" style={{width:280}}/><Select showSearch optionFilterProp="label" placeholder="选择 PR 查看详细回执及操作" style={{minWidth:260,maxWidth:'100%'}} value={selectedNumber ?? undefined} onChange={setSelectedNumber} options={visiblePRs.map(row=>({value:row.number,label:'#'+row.number+' '+row.title}))}/></Space>
    <Modal title={repairPR ? 'PR #' + repairPR.number + ' · 合并冲突处理' : '合并冲突'}
      open={repairNumber !== null} onCancel={() => { if (!repairing) setRepairNumber(null) }}
      onOk={() => void createRepairTask()} okText="创建 / 查看修复任务"
      confirmLoading={repairing} okButtonProps={{disabled: data.stale || !repairPR?.conflict?.blocked || Boolean(repairIssueUrl)}}>
      <Alert showIcon type="error" message="合并冲突阻止当前基线测试"
        description="代码平台已判定此 PR 与当前目标分支冲突。旧版测试通过并不等于当前基线通过；解除 Draft 也无法修复冲突。" />
      <Descriptions size="small" column={1} style={{marginTop:12}} items={[
        {key:'head', label:'PR HEAD',children:<Typography.Text code copyable>{repairPR?.head}</Typography.Text>},
        {key:'base', label:'当前目标基线',children:<Typography.Text code copyable>{repairPR?.conflict?.base_sha}</Typography.Text>},
        {key:'count', label:'PR 修改文件数',children:repairPR?.conflict?.candidate_files.length ?? 0},
      ]}/>
      <Typography.Paragraph strong style={{marginTop:12}}>需要检查的文件（不是确认存在冲突的文件）</Typography.Paragraph>
      <div style={{maxHeight:190,overflowY:'auto',background:'var(--app-subtle)',padding:12,borderRadius:8}}>
        {(repairPR?.conflict?.candidate_files ?? []).length ?
          repairPR?.conflict?.candidate_files.map((name) =>
            <div key={name}><Typography.Text code>{name}</Typography.Text></div>) :
          <Typography.Text type="secondary">尚未返回文件列表，请打开 PR 查看变更。</Typography.Text>}
      </div>
      <Typography.Paragraph style={{marginTop:12}}>
        <Typography.Link href={repairPR?.url} target="_blank" rel="noreferrer">打开 PR 并查看冲突</Typography.Link>
      </Typography.Paragraph>
      <Typography.Paragraph type="secondary">点击“创建 / 查看修复任务”会在当前仓库建立去重的 Issue，
        记录精确 SHA、阻塞原因和需检查的文件。开发任务可认领修复；完成后仍须重新通过精确候选测试。此操作不会合并、覆盖代码或解除 Draft。</Typography.Paragraph>
      {repairIssueUrl && <Alert showIcon type="success" message="冲突修复任务已就绪"
        description={<Typography.Link href={repairIssueUrl} target="_blank" rel="noreferrer">打开修复任务</Typography.Link>} />}
      {repairError && <Alert showIcon type="error" message={repairError}/>}
    </Modal>
    <Modal title="确认解除 Draft，进入自动合并流程" open={releaseNumber !== null}
      onCancel={() => { if (!releasing) setReleaseNumber(null) }}
      onOk={() => void approveDraft()} okText="解除 Draft"
      confirmLoading={releasing}
      okButtonProps={{ disabled: !proposed || data.stale || proposed.merge_state !== 'draft' }}>
      <Typography.Paragraph>此操作仅解除 PR 草稿并记录当前 HEAD 的负责人审查授权，不会直接合并或部署。之后仍须针对最新 preview 基线重新做精确候选测试，通过全部合并门禁才会自动合并。</Typography.Paragraph>
      <Typography.Paragraph strong>PR #{proposed?.number} · {proposed?.title}</Typography.Paragraph>
      <Typography.Text code copyable style={{overflowWrap:'anywhere'}}>{proposed?.head}</Typography.Text>
      {releaseError && <Alert type="error" showIcon message={releaseError} style={{marginTop:12}} />}
    </Modal>
    <Drawer title={selected ? 'PR #' + selected.number + ' · 测试与发布详情' : '测试详情'} open={selectedNumber !== null} onClose={() => setSelectedNumber(null)} width="min(460px, 100vw)">
      {selected ? <Flex vertical gap="middle"><Typography.Text strong>{selected.title}</Typography.Text>
        <Descriptions bordered size="small" column={1} items={[
          {key:'status',label:'测试状态',children: selected.conflict?.blocked ? <Tag color="error">冲突阻止测试</Tag> : receiptStatus(selected, data.stale)},
          {key:'conflict',label:'合并门禁',children:selected.conflict?.blocked ? <Button danger onClick={() => {setSelectedNumber(null);setRepairNumber(selected.number)}}>查看并处理冲突</Button> : '未确认冲突'},
          {key:'stage',label:'测试阶段',children:progressLabels[selected.test.progress?.phase??'']??phaseLabels[selected.test.phase ?? ''] ?? '未记录'},
          {key:'heartbeat',label:'最近心跳',children:selected.test.progress ? <Space>{formatDate(selected.test.progress.heartbeat_at)}{selected.test.progress.heartbeat_stale&&<Tag color="warning">超时 · 待核查</Tag>}</Space> : '未记录'},
          {key:'start',label:'开始时间',children:formatDate(selected.test.started_at ?? null)},
          {key:'end',label:'结束时间',children:formatDate(selected.test.finished_at ?? null)},
          {key:'duration',label:'测试耗时',children:duration(selected.test.progress?.elapsed_seconds ?? selected.test.duration_seconds)},
          {key:'rate',label:'Pytest 通过率',children:passRate(selected)},
          {key:'head',label:'PR HEAD',children:<Typography.Text copyable code style={{overflowWrap:'anywhere'}}>{selected.head}</Typography.Text>},
          {key:'base',label:'当前基线',children:selected.base ?? '未记录'},
          ...(selected.test.previous_pass ? [{key:'previousPass',label:'历史测试通过（不作为当前授权）',children:<Flex vertical gap={2}><span>{formatDate(selected.test.previous_pass.finished_at)}</span><Typography.Text code copyable>base {selected.test.previous_pass.base}</Typography.Text><Typography.Text code copyable>merge {selected.test.previous_pass.merge}</Typography.Text></Flex>}] : []),
          {key:'tested',label:'测试候选 SHA',children:selected.test.tested_merge ?? '未记录'},
          {key:'merge',label:'合并 SHA',children:selected.merge_sha ?? '未合并'},
          {key:'mergedAt',label:'合并时间',children:formatDate(selected.merged_at)},
          {key:'deploy',label:'部署状态',children:deployLabels[selected.deployment.state]},
          {key:'deployAt',label:'部署时间',children:formatDate(selected.deployment.at)},
        ]}/>
        {['open', 'draft'].includes(selected.merge_state) && (() => {
          const detail = receiptPresentation(selected.test.receipt_diagnostic, data.stale)
          return <Alert showIcon type={detail.matched ? 'info' : 'warning'} message={detail.label}
            description={<Flex vertical gap={4}>
              <Typography.Text>{detail.hint}</Typography.Text>
              <Typography.Text type="secondary">来源：{selected.test.receipt_diagnostic?.source === 'gitea_exact_candidate' ? 'Gitea Actions 精确候选' : selected.test.receipt_diagnostic?.source === 'github_raw_statuses' ? '历史测试回执' : '未记录'}；时间：{formatDate(selected.test.receipt_diagnostic?.at ?? null)}。仅诊断，不触发部署。</Typography.Text>
              <Space><Button size="small" disabled={cooling} onClick={onRefresh}>立即同步</Button><Typography.Link href={selected.url} target="_blank" rel="noreferrer">核对 PR</Typography.Link></Space>
            </Flex>} />
        })()}
        <Space wrap>
          {selected.conflict?.blocked && <Button danger disabled={data.stale} onClick={()=>{setSelectedNumber(null);setRepairNumber(selected.number);setRepairError(null);setRepairIssueUrl(null)}}>处理冲突</Button>}
          {data.can_release_draft && selected.merge_state==='draft' && <Button disabled={data.stale || releasedNumbers.includes(selected.number)} onClick={()=>{setReleaseError(null);setReleaseNumber(selected.number)}}>解除 Draft</Button>}
        </Space>
        {['failure','error'].includes(selected.test.state)&&<FailureReceiptPanel key={selected.number+selected.head} row={selected} stale={data.stale} api={failureApi} onRefresh={onRefresh}/>}
        <Card size="small" title="测试日志安全摘要">
          {selected.test.failure_report && <Card size="small" title="结构化失败报告">
            <Typography.Text type="secondary">运行 ID：{selected.test.failure_report.run_id}；诊断信息不作为合并授权。</Typography.Text>
            {selected.test.failure_report.failures.length ? selected.test.failure_report.failures.map((item,i)=><div key={i}><Typography.Text code>{item.file}{item.line ? ':'+item.line+':'+item.column : ''}{item.test ? '::'+item.test : ''} · {item.category}</Typography.Text></div>) : <Typography.Text>未提取到可安全展示的失败用例，请核对宿主日志。</Typography.Text>}
          </Card>}
          {selected.log?.pytest ? <Descriptions column={1} size="small" items={Object.entries(selected.log.pytest).map(([name,n])=>({key:name,label:name,children:n}))}/> : <Typography.Text type="secondary">未取得匹配本次测试的本机计数。可在代码平台核对回执；原始日志保留在 Mac mini。</Typography.Text>}
          <Typography.Paragraph type="secondary" style={{margin:'8px 0 0'}}>通过率 = passed / (passed + failed + errors + xpassed)，不计跳过、预期失败及未执行用例。前端构建结果单独以阶段回执记录。</Typography.Paragraph>
        </Card><Typography.Link href={selected.url} target="_blank" rel="noreferrer">查看 PR</Typography.Link></Flex> : <Empty description="记录已更新或不可用"/>}
    </Drawer>
  </Flex>
}

export function DevelopmentTasksPage({ data, loading, onRefresh, onLoadMore, onPageOrderChange, onNewRequirement, rememberTree, taskJump, onReleaseDraft, onRequestRepair, failureApi }: {
  failureApi: FailureApi
  data: TaskSnapshot | null
  loading: boolean
  onRefresh: () => void
  onLoadMore: () => Promise<void>
  onPageOrderChange: (order:string) => void
  onNewRequirement: () => void
  rememberTree?: boolean
  taskJump?: {key:string;sequence:number}|null
  onReleaseDraft: (number: number, head: string) => Promise<void>
  onRequestRepair: (number: number, head: string, base: string) => Promise<{url: string; created: boolean}>
}) {
  const [taskSelected, setTaskSelected] = useState<string | null>(null)
  useEffect(()=>{if(taskJump)setTaskSelected(taskJump.key)},[taskJump])
  const [filter, setFilter] = useState('current')
  const [search, setSearch] = useState('')
  const [searchExpanded,setSearchExpanded]=useState<string[]|null>(null)
  const [order,setOrder]=useState('number_desc')
  const [loadingMore,setLoadingMore]=useState(false)
  const [view,setView]=useState<'board'|'list'>('list')
  const [treeExpanded,setTreeExpanded]=useState<string[]|null>(()=>{try{if(rememberTree===false)return null;const raw=localStorage.getItem(expandedKey);return raw===null?null:parseExpanded(JSON.parse(raw))}catch{return null}})
  const [treeWidths,setTreeWidths]=useState<number[]>(()=>{try{return parseWidths(JSON.parse(localStorage.getItem(widthsKey)??'null'))}catch{return [...defaultWidths]}})
  const [version,setVersion]=useState('all')
  useEffect(()=>{try{localStorage.setItem(widthsKey,JSON.stringify(treeWidths))}catch{/* optional preference */}},[treeWidths])
  useEffect(()=>{try{if(rememberTree!==false&&treeExpanded!==null)localStorage.setItem(expandedKey,JSON.stringify(treeExpanded))}catch{/* optional preference */}},[treeExpanded,rememberTree])
  function resizeColumn(index:number,value:number){setTreeWidths(old=>old.map((w,i)=>i===index?clampWidth(index,value):w))}
  function startResize(e:ReactPointerEvent<HTMLSpanElement>,index:number){
    if(e.button!==0)return
    e.preventDefault();e.stopPropagation()
    const handle=e.currentTarget,origin=e.clientX,width=treeWidths[index],pointer=e.pointerId
    handle.setPointerCapture(pointer)
    const move=(event:PointerEvent)=>{if(event.pointerId===pointer)resizeColumn(index,width+event.clientX-origin)}
    const stop=()=>{handle.removeEventListener('pointermove',move);handle.removeEventListener('lostpointercapture',stop)}
    handle.addEventListener('pointermove',move);handle.addEventListener('lostpointercapture',stop)
  }
  function columnTitle(label:string,index:number){return <span className="task-tree-header">{label}{index<6&&<span className="task-tree-resizer" role="separator" aria-label={'调整'+label+'列宽'} aria-orientation="vertical" aria-valuemin={minimumWidths[index]} aria-valuemax={maximumWidth} aria-valuenow={treeWidths[index]} tabIndex={0} onPointerDown={e=>startResize(e,index)} onKeyDown={e=>{if(['ArrowLeft','ArrowRight','Home','End'].includes(e.key)){e.preventDefault();e.stopPropagation();resizeColumn(index,e.key==='Home'?minimumWidths[index]:e.key==='End'?maximumWidth:treeWidths[index]+(e.key==='ArrowLeft'?-12:12))}}}/>}</span>}
  const [prDetail,setPRDetail]=useState<number|null>(null)
  const [diagnosticsOpen,setDiagnosticsOpen]=useState(false)
  const [owner,setOwner]=useState('all')
  const [urgency,setUrgency]=useState('all')
  const [healthOpen,setHealthOpen]=useState(false)
  const [expanded,setExpanded]=useState<Record<string,number>>({})
  const retryAt = data?.github_retry_at
  const cooling = Boolean(retryAt && retryAt * 1000 > Date.now())
  const category = taskCategory
  const priority:Record<string,number>={blocked:0,review:1,testing:2,active:3,todo:4,done:5,closed:6}
  const lanes=[{key:'blocked',label:'受阻 / 失败'},{key:'todo',label:'待开发'},{key:'active',label:'开发中'},{key:'testing',label:'测试中'},{key:'review',label:'待验收 / 发布'},{key:'done',label:'已完成'},{key:'closed',label:'已关闭'}]
  const urgencyOf=(t:DevelopmentTask)=>/\bP[0-3]\b/i.exec(t.title)?.[0].toUpperCase() ?? '未标记'
  const allTasks=data?.tasks ?? []
  const versions=data?.task_summary?.versions ?? [...new Set(allTasks.map(t=>versionLabel(t.title)))].sort(compareVersions)
  const displayMetrics=workspaceDisplayMetrics(data)
  const timestamp=(t:DevelopmentTask)=>{const ts=Date.parse(t.updated_at ?? '');return Number.isFinite(ts)?ts:0}
  const visibleTasks = [...allTasks].filter(t => {
    const c=category(t)
    return (version==='all'||versionLabel(t.title)===version) && (owner==='all' || (t.owner || '未指定')===owner) && (urgency==='all' || urgencyOf(t)===urgency) && (filter==='all' || (filter==='current' && c!=='done' && c!=='closed') || (filter==='doing'&&['active','testing'].includes(c)) || filter===c) &&
      matchesSearch(search,[t.number,t.title,t.owner,t.github_actor,t.note,t.status,t.delivery_status,...(t.pr_numbers??[]),...(t.prs??[]).flatMap(p=>[p.number,p.title,p.merge_sha,phaseLabels[p.test?.phase??'']]),...(data?.pr_tracking?.prs??[]).filter(p=>t.pr_numbers?.includes(p.number)).flatMap(p=>[p.head,p.base,p.head_branch,p.title,ciLabels[p.test.state],phaseLabels[p.test.phase??'']])])
  }).sort((a,b)=>{
    if(order==='number_desc')return Math.max(b.number,...(b.pr_numbers??[]))-Math.max(a.number,...(a.pr_numbers??[]))||b.number-a.number
    if(order==='number_asc')return a.number-b.number
    if(order==='work'){
      const diff=priority[category(a)]-priority[category(b)]
      if(diff)return diff
    }
    return timestamp(b)-timestamp(a)||b.number-a.number
  })
  const selectedTask = data?.tasks.find(task => taskIdentity(task) === taskSelected)
  const sync = data?.refresh_status
  const syncing = sync?.state === 'queued' || sync?.state === 'running'
  const activeSync=data?.active_refresh_status
  const healthBad=activeSync?.state==='failed'||sync?.state==='failed'||sync?.state==='interrupted'||Object.values(sync?.token_health ?? {}).some(item=>item.state!=='ok')
  const owners=data?.task_summary?.owners ?? [...new Set(allTasks.map(t=>t.owner || '未指定'))].sort()
  async function nextTaskPage(){setLoadingMore(true);try{await onLoadMore()}finally{setLoadingMore(false)}}
  const taskKey=taskIdentity
  const shownLanes=lanes.filter(l=>filter==='all'||filter===l.key||(filter==='doing'&&['active','testing'].includes(l.key))||(filter==='current'&&!['done','closed'].includes(l.key)))
  type TreeRow = {key:string; kind:'version'|'task'|'pr'|'reference'|'candidate'|'test'|'merge'|'deploy'; title:string; task:DevelopmentTask; pr?:LinkedPR; tracked?:PRRecord; children?:TreeRow[]}
  const seenPRs=new Set<number>()
  const taskRows:TreeRow[]=[...visibleTasks].sort((a,b)=>compareVersions(versionLabel(a.title),versionLabel(b.title))).map(t=>{
    const key=taskKey(t)
    const numbers=[...new Set([...(t.pr_numbers??[]),...(t.prs??[]).map(p=>p.number),...(t.pr_number?[t.pr_number]:[])])]
    const children:TreeRow[]=numbers.map(n=>{
      const tracked=data?.pr_tracking?.prs.find(p=>p.number===n)
      const linked=t.prs?.find(p=>p.number===n)
      // Only display metadata may be reused; test identity and states come from one source.
      const pr:LinkedPR=tracked?{...tracked,owner:linked?.owner,delivery_state:linked?.head===tracked.head&&linked?.base===tracked.base?linked?.delivery_state:undefined}:linked??{number:n}
      const rowKey=key+'-pr-'+n
      const title='#'+n+' '+(pr.title??tracked?.title??'关联代码')
      if(seenPRs.has(n))return {key:rowKey,kind:'reference',title:title+' · 共享 PR 引用',task:t,pr,tracked}
      seenPRs.add(n)
      const candidate=candidateKey(pr.head,pr.base)
      const test:TreeRow={key:rowKey+'-test-'+(candidate??'unknown'),kind:'test',title:'测试 / 回执',task:t,pr,tracked}
      const candidateRow:TreeRow={key:rowKey+'-candidate-'+(candidate??'unknown'),kind:'candidate',title:candidate?'候选 HEAD '+pr.head?.slice(0,10)+' / BASE '+pr.base?.slice(0,10):'候选身份未核实',task:t,pr,tracked,children:[test]}
      return {key:rowKey,kind:'pr',title,task:t,pr,tracked,children:[candidateRow,
        {key:rowKey+'-merge',kind:'merge',title:'合并',task:t,pr,tracked},
        {key:rowKey+'-deploy',kind:'deploy',title:'部署',task:t,pr,tracked},
      ]}
    })
    return {key,kind:'task',title:'#'+t.number+' '+t.title,task:t,tracked:children.length===1&&children[0].tracked?.test.previous_pass&&['unknown','pending'].includes(children[0].tracked.test.state)?children[0].tracked:undefined,children:children.length?children:undefined}
  })
  const groups=new Map<string,TreeRow[]>()
  for(const row of taskRows){const label=versionLabel(row.task.title);const group=groups.get(label)??[];group.push(row);groups.set(label,group)}
  const treeRows:TreeRow[]=[...groups].sort(([a],[b])=>compareVersions(a,b)).map(([label,children])=>({key:'version-'+label,kind:'version',title:label+' · '+children.length+' 项任务',task:children[0].task,children}))
  const expandableKeys=(rows:TreeRow[]):string[]=>rows.flatMap(row=>row.children?.length?[row.key,...expandableKeys(row.children)]:[])
  const errorKeys=treeRows.flatMap(group=>{const bad=(group.children??[]).filter(row=>category(row.task)==='blocked');return bad.length?[group.key,...expandableKeys(bad)]:[]})
  const visibleExpanded=visibleTreeExpansion(search,treeExpanded,searchExpanded,treeRows.map(r=>r.key),expandableKeys(treeRows))
  function updateExpansion(keys:string[]){if(search.trim())setSearchExpanded(keys);else setTreeExpanded(old=>mergeVisibleExpansion(old,expandableKeys(treeRows),keys))}
  const recentPRs=[...(data?.pr_tracking?.prs??[])].filter(p=>Number.isFinite(Date.parse(p.test.finished_at??''))).sort((a,b)=>Date.parse(b.test.finished_at!)-Date.parse(a.test.finished_at!))
  const recentWindow=recentPRs.filter(p=>{const age=Date.now()-Date.parse(p.test.finished_at!);return age>=0&&age<=7*24*60*60*1000})
  const tasks = <Flex vertical gap={8} className="task-dashboard">
      {cooling && retryAt && <Alert type="warning" showIcon message="Gitea API 冷却中，继续显示最近记录" description={'预计 ' + new Date(retryAt * 1000).toLocaleString() + ' 自动恢复同步'}/>}
      {activeSync?.state==='failed'&&<Alert type="error" showIcon message="活跃任务同步失败 · 保留已有记录" description={activeSync.reason??'原因未记录'} action={<Button size="small" disabled={cooling} onClick={onRefresh}>重试同步</Button>}/>}
      {(sync?.state==='failed'||sync?.state==='interrupted')&&<Alert type="error" showIcon message="历史任务同步失败 · 保留已有记录" description={sync.reason??'同步中断，原因未记录'} action={<Button size="small" disabled={cooling} onClick={onRefresh}>重试同步</Button>}/>}
      <Drawer title="同步及异常诊断" open={diagnosticsOpen} onClose={()=>setDiagnosticsOpen(false)} width="min(460px,100vw)">
        <Flex vertical gap={8}>
      {sync && sync.state !== 'unknown' && <Alert showIcon
        type={sync.state === 'failed' || sync.state === 'interrupted' ? 'warning' : sync.state === 'success' ? 'success' : 'info'}
        message={syncing ? '后台同步中 · 可继续操作' : sync.state === 'success' ? '最近同步成功' : '同步未完成 · 保留已有记录'}
        description={`阶段：${sync.phase ?? '等待领取'}；Gitea 请求：${sync.requests ?? 0}；耗时：${sync.elapsed_seconds ?? 0}秒${sync.reason ? '；原因：' + sync.reason : ''}`}/>}

      {sync?.token_health && Object.keys(sync.token_health).length > 0 && <Card size="small" className="task-health" title={<Button type="text" onClick={()=>setHealthOpen(!healthOpen)} aria-expanded={healthOpen || healthBad}>Gitea 凭据健康检测 · {healthBad ? "存在异常" : sync?.token_health_checked_at ? "上次只读检测通过" : "历史检测记录"} {healthOpen || healthBad ? "▾" : "▸"}</Button>}>
        {(healthOpen || healthBad) && <>
        <Descriptions size="small" column={1} items={Object.entries(sync.token_health).map(([key, item])=>({
          key, label: ({identity:'REST 身份',rate_limit:'API 额度',repository:'仓库读取权限',graphql:'GraphQL 读取',issues:'Issues 接口',pulls:'Pull Requests 接口'} as Record<string,string>)[key] ?? key,
          children: <Space wrap><Tag color={item.state==='ok'?'success':'error'}>{item.state==='ok'?'通过':'失败'}</Tag>
            {item.login ?? item.permission ?? item.reason ?? ''}
            {item.remaining != null ? `${item.remaining}/${item.limit}` : ''}
            {item.permissions ? Object.entries(item.permissions).map(([k,v])=>`${k}:${v?'是':'否'}`).join('；') : ''}
            {item.elapsed_seconds != null ? `${item.elapsed_seconds}秒` : ''}</Space>
        }))}/>
        <Typography.Text type="secondary">检测时间：{formatDate(sync.token_health_checked_at ?? null)}。只读检测不代表写入或合并授权；实际同步错误优先显示。</Typography.Text></>}
      </Card>}
      {data?.stale && <Alert type="warning" showIcon message={
        data?.synced_at ? '任务数据同步异常，以下保留最近有效记录。' : '等待从 Gitea 同步开发任务。'
      } description={data.sync_status?.sanitized_error ? `原因：${data.sync_status.sanitized_error}` : undefined} />}
      {(data?.stale ? data?.sync_status?.last_success_at : data?.synced_at) && <Typography.Text type="secondary">任务数据最近成功同步 {formatDate((data?.stale ? data?.sync_status?.last_success_at : data?.synced_at) ?? null)}{data?.sync_status?.last_attempt_at ? ` · 最近尝试 ${formatDate(data.sync_status.last_attempt_at)}` : ''}</Typography.Text>}
      <Typography.Text type="secondary">最近轮询：{data?.issue_poll?.last_polled_at ? formatDate(data.issue_poll.last_polled_at) : '尚未成功'}。下次触发：{data?.issue_poll?.next_trigger ?? '尚未取得议题轮询记录'}</Typography.Text>
        </Flex>
      </Drawer>
      <div className="task-kpis">{[
        {key:'all',tone:'todo',label:'全部任务',count:displayMetrics?.tasks??0,icon:<UnorderedListOutlined/>,detail:'工作空间 · 同步记录'},
        {key:'doing',tone:'active',label:'正在进行',count:displayMetrics?.active??0,icon:<ThunderboltOutlined/>,detail:'开发 / 测试'},
        {key:'review',tone:'review',label:'等待验收',count:displayMetrics?.review??0,icon:<ClockCircleOutlined/>,detail:'需要业务确认'},
        {key:'blocked',tone:'blocked',label:'异常 / 受阻',count:displayMetrics?.blocked??0,icon:<ExclamationCircleOutlined/>,detail:'需要处理'},
      ].map(l=><button key={l.key} type="button" className={"task-kpi task-tone-"+l.tone+(filter===l.key?" is-selected":"")} aria-pressed={filter===l.key} onClick={()=>setFilter(filter===l.key?"current":l.key)}><span className="task-stat-label"><span>{l.label}</span><span className="task-stat-icon">{l.icon}</span></span><strong>{data?.synced_at?String(l.count).padStart(2,'0'):'—'}</strong><span className="task-stat-detail">{l.detail}</span></button>)}</div>
      <section className="task-delivery-panel" aria-label="开发与交付">
      <div className="task-section-heading"><span className="task-section-title"><strong>开发与交付</strong><Tag>{view==='list'?'树形视图':'看板'}</Tag></span>{view==='list'&&<Space wrap size={4} className="task-tree-actions"><Button type="text" size="small" onClick={()=>updateExpansion(expandableKeys(treeRows))}>全部展开</Button><Button type="text" size="small" onClick={()=>updateExpansion([])}>全部折叠</Button><Button type="text" size="small" onClick={()=>updateExpansion(errorKeys)}>展开异常</Button><Button type="text" size="small" onClick={()=>setTreeWidths([...defaultWidths])}>恢复列宽</Button></Space>}</div>
      <Space wrap className="task-toolbar">
        <Input.Search allowClear placeholder="搜索任务、PR、负责人、版本或状态" value={search} onChange={e=>{setSearch(e.target.value);setSearchExpanded(null)}} className="task-search"/>
        <Select value={filter} onChange={setFilter} aria-label="任务状态" style={{width:220}} options={[
          {value:'current',label:'当前任务'},{value:'all',label:'全部任务'},{value:'doing',label:'正在进行'},{value:'todo',label:'待开发'},{value:'active',label:'开发中'},
          {value:'blocked',label:'受阻 / 失败'},{value:'testing',label:'测试中'},{value:'review',label:'待验收 / 发布'},
          {value:'done',label:'已完成'},{value:'closed',label:'已关闭'}
        ]}/>
        <Select aria-label="版本" value={version} onChange={setVersion} style={{width:220}} options={[{value:'all',label:'全部版本'},...versions.map(v=>({value:v,label:v}))]}/>
        <Popover trigger="click" placement="bottomRight" title="更多筛选和视图" content={<Space direction="vertical" className="task-advanced-filters" size={8}>
        <Select value={order} onChange={value=>{setOrder(value);onPageOrderChange(value)}} style={{width:155}} options={[
          {value:'work',label:'当前工作优先'},{value:'updated',label:'最近更新优先'},
          {value:'number_desc',label:'编号从新到旧'},{value:'number_asc',label:'编号从旧到新'}
        ]}/>
        <Select aria-label="负责人" value={owner} onChange={setOwner} style={{minWidth:130}} options={[{value:"all",label:"全部负责人"},...owners.map(v=>({value:v,label:v}))]}/>
        <Select aria-label="优先级" value={urgency} onChange={setUrgency} style={{minWidth:110}} options={[{value:"all",label:"全部优先级"},...["P0","P1","P2","P3","未标记"].map(v=>({value:v,label:v}))]}/>
        <Space.Compact><Button aria-pressed={view==="board"} type={view==="board"?"primary":"default"} icon={<AppstoreOutlined/>} onClick={()=>setView("board")}>看板</Button><Button aria-pressed={view==="list"} type={view==="list"?"primary":"default"} icon={<UnorderedListOutlined/>} onClick={()=>setView("list")}>任务树</Button></Space.Compact>
        </Space>}><Button>更多筛选</Button></Popover>
        <Typography.Text type="secondary" title={filter==='current'?'历史任务已隐藏；可通过状态筛选查看':'当前筛选结果 / 已加载任务'}>{visibleTasks.length} / {allTasks.length} 条（总计 {data?.total_tasks ?? allTasks.length}）</Typography.Text>
      </Space>
      {data?.has_more&&<Alert type="info" showIcon message={`按需分页：已加载 ${allTasks.length} / ${data.total_tasks ?? allTasks.length} 条。搜索和筛选覆盖已加载记录；逐页浏览可扩大范围，加载到末页后即可覆盖完整历史。`} style={{marginBottom:8}}/>}
      {visibleTasks.length===0&&data?.has_more&&<Alert type="info" showIcon message="当前已加载记录没有匹配项；其余历史尚未读取，继续加载后可扩大搜索和筛选范围。" style={{marginBottom:8}}/>}
      {data?.has_more&&<Button style={{marginBottom:8}} loading={loadingMore} onClick={()=>void nextTaskPage()}>加载下一批任务（最多 100 条）</Button>}
      {view==='board' ? <div className="task-board" aria-label="开发任务看板">
        {shownLanes.map(l=>{
          const items=visibleTasks.filter(t=>category(t)===l.key)
          const limit=expanded[l.key]??12
          return <section className={"task-lane task-tone-"+l.key} key={l.key}>
            <header><span>{l.label}</span><strong>{items.length}</strong></header>
            <div className="task-lane-body">
              {!items.length&&<Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无任务"/>}
              {items.slice(0,limit).map(t=><article className="task-tile" key={taskKey(t)}>
                <Typography.Link className="task-tile-title" href={t.url} target="_blank" rel="noreferrer">#{t.number} {t.title}</Typography.Link>
                <Space size={[4,4]} wrap>{urgencyOf(t)!=='未标记'&&<Tag color={urgencyOf(t)==='P0'?'error':'default'}>{urgencyOf(t)}</Tag>}<Tag>{t.source==='pr'?'代码任务':t.origin==='feedback'?'意见反馈':'需求任务'}</Tag></Space>
                {l.key==='blocked'&&<div className="task-blocked">{t.delivery_status??t.status}{t.test_failures?.length? ' · '+t.test_failures.map(f=>'#'+f.number+' '+(phaseLabels[f.phase??'']??'测试失败')).join('、'):''}</div>}
                <div className="task-meta"><UserOutlined/> <span>{t.owner||'未指定'}</span></div>
                <div className="task-meta"><BranchesOutlined/> <span>{t.pr_numbers?.slice(0,3).map(n=>'#'+n).join('、')||'暂无关联 PR'}{(t.pr_numbers?.length??0)>3&&' +'+((t.pr_numbers?.length??0)-3)}</span></div>
                <div className="task-meta"><ClockCircleOutlined/> <span>{formatDate(t.updated_at)}</span></div>
                <div className="task-stage">{t.delivery_status??t.status}</div>
                <div className="task-pipeline"><span>测试 {t.test_failures?.length?<Tag color="error">失败</Tag>:t.test_state?ciTag(t.test_state):'—'}</span><span>合并 <Tag color={t.merge_state==='merged'?'success':'default'}>{mergeLabels[t.merge_state??'']??'未记录'}</Tag></span><span>部署 <Tag color={['running','deployed'].includes(t.deployment_state??'')?'success':t.deployment_state==='failed'?'error':'default'}>{deployLabels[t.deployment_state??'']??'未记录'}</Tag></span></div>
                <div className="task-tile-footer"><Button type="link" size="small" onClick={()=>setTaskSelected(taskKey(t))}>查看详情 <RightOutlined/></Button></div>
              </article>)}
              {items.length>limit&&<Button block onClick={()=>setExpanded(v=>({...v,[l.key]:limit+12}))}>加载更多（剩余 {items.length-limit}）</Button>}
            </div>
          </section>
        })}
      </div> : <>
      <Table<TreeRow> className="task-tree-table" rowKey="key" rowClassName={r=>'task-tree-'+r.kind} size="small" tableLayout="fixed" loading={loading} dataSource={treeRows} virtual scroll={{x:treeWidths.reduce((a,b)=>a+b,0),y:520}} pagination={false}
        expandable={{expandedRowKeys:visibleExpanded,onExpandedRowsChange:keys=>updateExpansion(keys.map(String)),indentSize:14}}
        locale={{emptyText:'暂无匹配任务'}}
        columns={[
          {title:columnTitle('任务 / 交付记录',0),dataIndex:'title',width:treeWidths[0],render:(title:string,r)=> r.kind==='version'?<Typography.Text strong>{title}</Typography.Text>:<Space size={4} className="task-tree-title"><Tag>{r.kind==='task'?(r.task.source==='pr'?'代码':'任务'):r.kind==='pr'||r.kind==='reference'?'PR':r.kind==='candidate'?'候选':'记录'}</Tag><Button type="link" size="small" className="task-tree-title-button" title={title} onClick={()=>r.kind!=='task'&&r.tracked?setPRDetail(r.tracked.number):setTaskSelected(taskKey(r.task))}>{title}</Button></Space>},
          {title:columnTitle('负责人 / 执行者',1),width:treeWidths[1],render:(_,r)=>r.kind==='version'?'—':r.kind==='task'?taskOwner(r.task):r.kind==='pr'?r.pr?.owner||'未记录':r.kind==='test'&&r.tracked?.test.progress&&!r.tracked.test.progress.heartbeat_stale?'历史测试心跳':'未记录'},
          {title:columnTitle('当前阶段 / 动作',2),width:treeWidths[2],render:(_,r)=>r.kind==='version'?'—':r.kind==='candidate'?(candidateKey(r.pr?.head,r.pr?.base)?'HEAD / BASE 已记录':'缺少精确候选证据'):r.kind==='task'?<div className="task-row-phase"><Tag color={statusColors[r.task.status]??'default'} title={r.task.delivery_status??r.task.status}>{r.task.delivery_status??r.task.status}</Tag>{r.task.note&&<Typography.Text type="secondary" ellipsis={{tooltip:r.task.note}}>{r.task.note}</Typography.Text>}</div>:r.kind==='test'?(r.tracked?.published_in_main?'已正式发布 · 交付时已通过':r.tracked?.delivered_preview?'交付时已通过 · PR 保留为交付证据':r.tracked?.test.progress?.phase?progressLabels[r.tracked.test.progress.phase]??r.tracked.test.progress.phase:!data?.pr_tracking?.stale&&r.tracked?.test.previous_pass&&r.tracked.test.state==='unknown'?'旧证据失效 · 待重新测试':phaseLabels[r.pr?.test?.phase??'']??'未记录'):r.kind==='merge'?(r.tracked?.published_in_main?'已正式发布':r.tracked?.delivered_preview?'已直接推送交付':mergeLabels[r.pr?.merge_state??'']??'未记录'):r.kind==='deploy'?(deployLabels[r.pr?.deployment?.state??'']??'未记录'):(mergeLabels[r.pr?.merge_state??'']??'未记录')},
          {title:columnTitle('测试',3),width:treeWidths[3],render:(_,r)=>r.kind==='version'||r.kind==='candidate'||r.kind==='reference'||r.kind==='merge'||r.kind==='deploy'?'—':r.kind==='task'&&r.task.published_in_main?<Tag color="success" style={{whiteSpace:'normal'}}>交付时已通过</Tag>:r.kind==='task'&&r.task.delivered_preview?<Tag color="success" style={{whiteSpace:'normal'}}>交付时已通过</Tag>:r.tracked?receiptStatus(r.tracked,data?.pr_tracking?.stale??true):r.kind==='task'&&r.task.test_failures?.length?<Tag color="error" style={{whiteSpace:'normal'}}>{!data?.pr_tracking?.stale&&r.task.delivery_status==='测试回执已发 · 等待修复'?'测试回执已发 · 等待修复':'失败'}</Tag>:(()=>{const state=rowTestState(r.kind,r.task.test_state,r.pr?.test?.state);return state?(r.kind!=='task'&&state==='success'?<Tag color="warning">通过记录 · 未核实</Tag>:ciTag(state)):'—'})()},
          {title:columnTitle('交付',4),width:treeWidths[4],render:(_,r)=>r.kind==='version'||r.kind==='candidate'||r.kind==='reference'||r.kind==='test'||r.kind==='merge'?'—':r.kind==='deploy'?deliveryTag(r.pr?.deployment?.state):deliveryTag(r.kind==='task'?r.task.delivery_state:r.pr?.delivery_state)},
          {title:columnTitle('最近活动',5),width:treeWidths[5],render:(_,r)=>r.kind==='version'||r.kind==='candidate'?'—':formatDate(r.kind==='task'?r.task.updated_at:r.kind==='test'?r.pr?.test?.finished_at??r.pr?.test?.started_at??null:r.kind==='deploy'?r.pr?.deployment?.at??null:r.pr?.merged_at??null)},
          {title:columnTitle('操作',6),width:treeWidths[6],render:(_,r)=>r.kind==='version'?'—':<Button type="text" size="small" icon={<MoreOutlined/>} aria-label={'查看 '+r.title+' 详情'} onClick={()=>r.kind!=='task'&&r.tracked?setPRDetail(r.tracked.number):setTaskSelected(taskKey(r.task))}/>},
        ]}/></>}
      {view==='list'&&<div className="task-tree-foot"><span>拖动列分隔线调整宽度 · 设置自动保存</span><span>版本按任务标题明确标记</span></div>}
      </section>
      <Space wrap size={8} className="task-sync-evidence"><Typography.Text type="secondary">运行 SHA：{data?.pr_tracking?.running_sha?.slice(0,10)??'未核实'} · 同步：{formatDate(data?.synced_at??null)}</Typography.Text><Tag color={data?.stale?'warning':'default'}>{!data?.synced_at?'尚未同步':data.stale?'数据过期':'最近记录'}</Tag><Button size="small" danger={healthBad} onClick={()=>setDiagnosticsOpen(true)}>同步及异常诊断</Button></Space>
      <div className="task-bottom-grid"><section className="foundation-overview-card" aria-label="最近活动"><div className="task-bottom-head"><h2>最近活动</h2><Tag>{data?.pr_tracking?.stale?'历史快照':'现有 PR 回执'}</Tag></div>{recentPRs.length?recentPRs.slice(0,3).map(p=><div className="foundation-activity-line" key={p.number}><span className="foundation-activity-icon"><ClockCircleOutlined/></span><div><Button type="link" size="small" className="task-recent-link" title={p.title} onClick={()=>setPRDetail(p.number)}>#{p.number} {p.title}</Button><small>{phaseLabels[p.test.phase??'']??ciLabels[p.test.state]??'未记录'} · {formatDate(p.test.finished_at??null)}</small></div></div>):<Typography.Text type="secondary">暂无可核实的测试结束记录</Typography.Text>}</section><section className="foundation-overview-card" aria-label="交付概况"><div className="task-bottom-head"><h2>交付概况</h2><Tag>最近 7 天 · 现有记录</Tag></div><Typography.Title level={3} style={{margin:'8px 0'}}>{data?.pr_tracking?.synced_at?recentWindow.length:'—'} <Typography.Text type="secondary">条 PR 测试结束记录</Typography.Text></Typography.Title><Typography.Text type="secondary">只统计当前快照中的 PR 最近测试结束时间，不等于完整运行次数。{data?.pr_tracking?.stale?'快照过期。':''}暂无完整历史趋势，暂不绘制图表。</Typography.Text></section></div>
    </Flex>
  return <Card className="task-page" title={<div className="task-heading"><span className="task-eyebrow">WORKSPACE / 开发交付</span><strong>开发任务</strong><small>一个工作台，追踪需求、开发、测试与交付。</small></div>} extra={<Space wrap><Button icon={<ReloadOutlined/>} onClick={onRefresh} loading={loading} disabled={syncing || cooling}>{cooling ? "额度冷却中" : syncing ? "同步中" : "立即同步"}</Button><Button type="primary" icon={<PlusOutlined/>} onClick={onNewRequirement}>提交需求</Button></Space>}>
    {tasks}
    {data?.pr_tracking && <div style={{marginTop:8}}><PRTrackingPage tasks={data.tasks} data={data.pr_tracking} onRefresh={onRefresh} cooling={cooling} onReleaseDraft={onReleaseDraft} onRequestRepair={onRequestRepair} failureApi={failureApi} selectedNumber={prDetail} setSelectedNumber={setPRDetail}/></div>}
    <Drawer title={selectedTask ? '#' + selectedTask.number + ' · 完整交付链路' : '交付链路'}
      open={taskSelected !== null} onClose={() => setTaskSelected(null)} width="min(460px, 100vw)">
      {selectedTask ? <Flex vertical gap="middle">
        <Typography.Text strong>{selectedTask.title}</Typography.Text>
        <Descriptions size="small" bordered column={1} items={[
          {key:'owner',label:'负责人',children:selectedTask.owner || '未指定'},
          {key:'actor',label:'代码平台账号',children:selectedTask.github_actor || '未记录'},
          {key:'claimed',label:'领取时间',children:formatDate(selectedTask.claimed_at ?? null)},
          {key:'started',label:'开发开始',children:formatDate(selectedTask.development_started_at ?? null)},
          {key:'stage',label:'当前阶段',children:selectedTask.delivery_status || selectedTask.status},
          {key:'source',label:'任务来源',children:selectedTask.source === 'pr' ? '独立代码任务' : '需求任务'},
          {key:'link',label:'关联 PR',children:selectedTask.pr_numbers?.length ? selectedTask.pr_numbers.map(n=>'#'+n).join('、') : '暂无关联'},
        ]}/>
        <Typography.Paragraph type="secondary">开发任务可对应多个 PR。测试成功不代表已发布，合并成功不代表完成验收；状态仅来自实际记录。</Typography.Paragraph>
        {(selectedTask.prs ?? []).map(pr => <Card key={pr.number} size="small"
          title={<Typography.Link href={pr.url} target="_blank" rel="noreferrer">PR #{pr.number} · {pr.title || '代码提交'}</Typography.Link>}>
          <Descriptions size="small" column={1} items={[
            {key:'dev',label:'开发负责人',children:pr.owner || '未指定'},
            {key:'ci',label:'测试回执',children:(() => {
              const tracked = data?.pr_tracking?.prs.find(r=>r.number===pr.number)
              return tracked ? receiptStatus(tracked, data?.pr_tracking?.stale ?? true) : (ciLabels[pr.test?.state || 'unknown'] || '尚未核实')
            })()},
            {key:'phase',label:'测试阶段',children:phaseLabels[pr.test?.phase ?? ''] ?? '未记录'},
            {key:'start',label:'测试开始',children:formatDate(pr.test?.started_at ?? null)},
            {key:'end',label:'测试结束',children:formatDate(pr.test?.finished_at ?? null)},
            {key:'branch',label:'开发分支',children:data?.pr_tracking?.prs.find(r=>r.number===pr.number)?.head_branch ?? '未记录'},
            {key:'targetBranch',label:'目标分支',children:data?.pr_tracking?.prs.find(r=>r.number===pr.number)?.base_branch ?? '未记录'},
            {key:'head',label:'PR HEAD',children:data?.pr_tracking?.prs.find(r=>r.number===pr.number)?.head ?? '未记录'},
            {key:'running',label:'当前应用运行 SHA',children:data?.pr_tracking?.running_sha ?? '尚未核实'},
            {key:'mergeSha',label:'合并 SHA',children:pr.merge_sha ?? '未记录'},
            {key:'merge',label:'合并状态',children:mergeLabels[pr.merge_state || ''] || '未记录'},
            {key:'mergedAt',label:'合并时间',children:formatDate(pr.merged_at ?? null)},
            {key:'deploy',label:'部署状态',children:deployLabels[pr.deployment?.state || ''] || '尚未核实'},
            {key:'deployAt',label:'部署时间',children:formatDate(pr.deployment?.at ?? null)},
          ]}/>
          {(() => {
            const tracked=data?.pr_tracking?.prs.find(r=>r.number===pr.number)
            return tracked&&['failure','error'].includes(tracked.test.state)?<FailureReceiptPanel key={tracked.number+tracked.head} row={tracked} stale={data?.pr_tracking?.stale??true} api={failureApi} onRefresh={onRefresh}/>:null
          })()}
        </Card>)}
        {!selectedTask.prs?.length && <Alert type="info" showIcon message="尚未找到明确关联的 PR"
          description="不会根据任务标题或编号猜测关联关系。代码提交需明确填写所对应的 Issue 编号。" />}
        <Typography.Link href={selectedTask.url} target="_blank" rel="noreferrer">查看原始任务记录</Typography.Link>
      </Flex> : <Empty description="任务记录已更新或暂不可用" />}
    </Drawer>
  </Card>
}
