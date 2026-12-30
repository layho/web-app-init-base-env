/// <reference types="vite/client" />
import React, { useEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { AppstoreOutlined, HistoryOutlined, ProfileOutlined, CloudDownloadOutlined, UnorderedListOutlined, RobotOutlined, ApiOutlined, SettingOutlined, UserOutlined, SunOutlined, CheckOutlined, BellOutlined, ClusterOutlined } from '@ant-design/icons'
import { Alert, Badge, Button, Card, ConfigProvider, Descriptions, Drawer, Empty, Flex, Form, Input, Modal, Popover, Select, Space, Switch, Table, Tabs, Tag, Typography, theme } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import 'antd/dist/reset.css'
import { ReleasePage, SystemLogPage } from './OperationsPage'
import type { AcceptanceSubmission, ReleaseHistory, SystemLogs } from './OperationsPage'
import { DevelopmentTasksPage, workspaceDisplayMetrics } from './DevelopmentTasksPage'
import { NotificationCenter } from './NotificationCenter'
import type { TaskSnapshot } from './DevelopmentTasksPage'
import { FoundationVersionPanel } from './ProjectInfoPage'
import type { ProjectInfo } from './ProjectInfoPage'
import { WorkbenchPage } from './v2/workbench/WorkbenchPage'
import { overviewEvidence } from './v2/workbench/facts'
import { HostOpsPage } from './HostOpsPage'
import { AgentPool, AgentProjectStatus, GitHubBudget } from './AgentPool'
import { SessionHistory } from './SessionHistory'
import { ModuleNav } from './ModuleNav'
import { credentialEntry, qualityEvidence } from './assembly-view.mjs'
import { WorkspaceShell } from './WorkspaceShell'
import { LoginPage } from './LoginPage'
import { FeedbackDelivery } from './FeedbackDelivery'
import { deliveryPhaseText } from './delivery-phase'
import { invalidateApiReads } from './api-read-cache.mjs'
import { ScreenshotPicker } from './ScreenshotPicker'
import { DocumentPicker } from './DocumentPicker'
import type { DevelopmentDocumentInput } from './DocumentPicker'
import { MarkdownPreview } from './MarkdownPreview'
import { widthsKey, expandedKey } from './task-tree-view'
import { getWorkspaceTheme, parseTheme, resolveTheme, themeStorageKey } from './workspace-theme.ts'
import type { ThemePreference } from './workspace-theme.ts'
import { readVersionBoundGuide } from './help-snapshot'
import type { VersionBoundGuide } from './help-snapshot'
import './appearance.css'
import type { Delivery } from './FeedbackDelivery'

type DeployStatus = { state: string; event: {at: string; code: string; sha: string; detail?: string} | null; last_successful_deployment?: {at:string; sha:string} | null; locked: boolean; age_seconds: number | null; requested_at: string | null; running_sha: string; rollback_failed: boolean; rollback_observer?: string | null; automatic_deployment_replacement?: "disabled" }
const rollbackObserverLabels: Record<string, string> = {
  verified: '独立观察器已核对回滚记录。',
  busy: '部署事务正在执行，独立观察器将在后续调度重查。',
  'probe-failed': '独立观察器无法核验服务，系统将重试。',
  unverified: '当前回滚证据不足，系统维持修复冻结并继续核查。',
  unavailable: '独立观察器无新鲜回执，系统维持修复冻结。',
}
const fetchReasonLabels: Record<string,string> = {proxy:'代理连接异常',authentication:'Git / SSH 认证或主机密钥校验失败',repository_access:'仓库访问失败',dns:'DNS 解析失败',timeout:'连接超时',network:'网络或远端服务异常',unknown:'原因未分类'}
const deployLabels: Record<string, string> = { request_waiting: "已登记请求，等待更新器领取", request_unacknowledged: "更新器未确认请求，请检查服务或锁", update_started: "更新器已开始检查", update_candidate: "已取得目标提交", update_dependencies: "检查依赖", update_test_build: "测试及构建中", update_restarting: "服务重启及健康验证中", update_ok: "本机部署成功", update_no_change: "已检查，无新提交", update_held: "目标提交被失败保护拦截", update_preflight_failed: "更新前置条件失败", update_fetch_failed: "更新检查拉取失败", update_fetch_retry: "Git 拉取重试中", update_dependencies_failed: "依赖检查失败", update_blocked: "更新等待数据库迁移", update_schema_failed: "数据库结构检查失败", update_test_build_failed: "测试或构建失败", update_restart_failed: "重启或健康检查失败", update_interrupted: "更新进程未完成", running_sha_mismatch: "运行版本与更新记录不一致", unknown: "尚无更新器回执" }

type AppBranding = { workspace_name: string; reference_name: string }
type RunningVersion = { version: string; running_sha: string; manual_update_available: boolean }
type Session = { username: string; csrf_token: string }
type AgentCapabilities = { host_management: boolean; application_agent: boolean; host_diagnostics: boolean; available?: boolean; stale?: boolean; snapshot_state?: string; sync_status?: {state:string;stale:boolean;last_attempt_at?:string|null;last_success_at?:string|null;sanitized_error?:string|null} }
type FeedbackInput = { category: string; message: string; task_name?: string; version_enabled?: boolean; screenshots?: string[]; documents?: DevelopmentDocumentInput[] }
type Feedback = Omit<FeedbackInput, 'documents'> & {
  id: number; status: string; github_issue_number: number | null
  task_name?: string | null; version?: string | null; version_enabled?: boolean
  created_at?: string | null; synced_at?: string | null
  claimed_at?: string | null; development_started_at?: string | null
  development_finished_at?: string | null; development_submitted_at?: string | null
  overall_status?: string; developer_reply?: string; delivered_sha?: string | null
  developer_pr?: number | null; issue_url?: string | null; pr_url?: string | null
  progress_synced_at?: string | null; progress_stale?: boolean
  developer_agent?: string | null; developer_actor?: string | null
  attachments?: {id:string;url:string}[]
  documents?: {id:string; name:string; kind:'pdf'|'html'; bytes:number; url:string; handoff?: string}[]
  legacy?: boolean; phase_text?: string; executor_label?: string
  next_trigger_label?: string; issue_label?: string
  issue_state_stale?: boolean; sync_error?: string
  issue_sync_status?: {state?:string;stale?:boolean;last_attempt_at?:string|null;last_success_at?:string|null;last_failure_at?:string|null;consecutive_failures?:number;next_retry_at?:string|null;sanitized_error?:string|null}
  delivery?: Delivery
}
const feedbackStatus: Record<string, { label: string; color: string }> = {
  draft: { label: '草稿', color: 'default' },
  pending_sync: { label: '待同步', color: 'default' },
  awaiting_claim: { label: '待领取', color: 'default' },
  claimed: { label: '已领取', color: 'blue' },
  in_progress: { label: '开发中', color: 'processing' },
  development_finished: { label: '开发完成', color: 'cyan' },
  submitted: { label: '已提交', color: 'blue' },
  ready_for_review: { label: '待验收', color: 'warning' },
  accepted: { label: '已验收', color: 'success' },
  legacy_migration_record: { label: '历史记录', color: 'default' },
  blocked: { label: '受阻', color: 'error' },
  rejected: { label: '验收不通过', color: 'error' },
  issue_closed: { label: 'Issue 已关闭', color: 'default' },
}
function nextTaskVersion(version?: string | null) {
  const match = /^(\d+)\.(\d+)\.(\d+)/.exec(version ?? '')
  return match ? `${match[1]}.${match[2]}.${Number(match[3]) + 1}` : null
}

function plainMarkdownSnippet(value: string) {
  return value.replace(/```[\s\S]*?```/g, ' ').replace(/[#>*_`]/g, ' ').replace(/\s+/g, ' ').trim()
}

function FeedbackStatus({ row }: { row: Feedback }) {
  const decision = row.delivery?.release_acceptance?.decision
  const state = row.legacy ? 'legacy_migration_record' : decision === 'accepted' ? 'accepted' : decision === 'rejected' || row.delivery?.current_stage === 'rejected' ? 'rejected' : row.overall_status ?? (row.status === 'synced' ? 'awaiting_claim' : 'pending_sync')
  const info = feedbackStatus[state] ?? { label: '状态未记录', color: 'default' }
  return <Space size={4} wrap><Tag color={info.color}>{info.label}</Tag>{row.progress_stale && <Tag>待刷新</Tag>}</Space>
}

const basePreview = import.meta.env.VITE_BASE_PREVIEW === "1"
const appName = basePreview ? "基座验收中心" : "Web App Foundation"
const navigation = [
  { key: 'workspace', label: '工作台', icon: <AppstoreOutlined /> },
  { key: 'feedback', label: '需求管理', icon: <ProfileOutlined /> },
  { key: 'tasks', label: '开发任务', icon: <UnorderedListOutlined /> },
  { key: 'releases', label: '更新记录', icon: <HistoryOutlined /> },
  { key: 'logs', label: '运行诊断', icon: <ProfileOutlined />, hidden: true },
  { key: 'agents', label: 'Agent 管理', icon: <RobotOutlined /> },
  { key: 'applications', label: '应用管理', icon: <ClusterOutlined /> },
  { key: 'hostops', label: '宿主机管理', icon: <CloudDownloadOutlined /> },
  { key: 'network', label: '网络管理', icon: <ApiOutlined /> },
  { key: 'notifications', label: '通知中心', icon: <BellOutlined /> },
  { key: 'modules', label: '业务模块', icon: <ClusterOutlined />, hidden: true },
  { key: 'settings', label: '系统设置', icon: <SettingOutlined /> },
] as const

type Page = (typeof navigation)[number]['key'] | 'feedback'
type NetworkProbe = {url?:string;tool?:string;consumer?:string;proxy?:boolean;mode?:string;state:string;code?:number|null;detail?:string;latency_ms?:number;classification?:string;diagnosis?:boolean}
type NetworkHistoryEntry = {at:number;proxy:string|null;summary:Record<string,string>}
type NetworkAction = {id:string;enabled:boolean;reason:string}
type NetworkAlert = {at:number;target:string;mode:string;classification:string;reason:string;notification:string}
type NetworkTicket = {id:string;kind:string;target?:string|null;mode?:string|null;started:boolean;automatic?:boolean}
type NetworkSnapshot = {
  latest:{observed_at:number|null;proxy:string|null;targets:Record<string,NetworkProbe>;registry_generation?:string}|null
  history:NetworkHistoryEntry[]
  freshness?:string
  registry?:{id:string;kind:string;consumer:string;modes:string[];direct?:string;source?:string}[]
  queue?:{pending:number;running:boolean;tickets:NetworkTicket[];limit:number;workers:number}
  alerts?:NetworkAlert[]
  actions?:NetworkAction[]
  clash?:{operable:boolean;owner:string;state?:string;reason:string}
  notification?:string
  accepted?:boolean
  ticket?:string
}
const githubIssues = null

function safeForgeUrl(value: unknown): string | undefined {
  if (typeof value !== 'string') return undefined
  try {
    const parsed = new URL(value)
    const github = parsed.protocol === 'https:' && parsed.hostname === 'github.com'
    const local = parsed.protocol === 'http:' && (parsed.hostname === '127.0.0.1' || parsed.hostname === 'localhost')
    if ((!github && !local) || parsed.username || parsed.password) return undefined
    return parsed.href
  } catch { return undefined }
}

function issueCollection(value: unknown): string | null {
  const href = safeForgeUrl(value)
  if (!href) return null
  const parsed = new URL(href)
  const parts = parsed.pathname.split('/').filter(Boolean)
  if (parts.length < 4 || parts[2] !== 'issues' || !/^[1-9]\d{0,6}$/.test(parts[3])) return null
  return `${parsed.origin}/${parts[0]}/${parts[1]}/issues`
}

class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message)
  }
}

let apiSessionScope = 'anonymous'
const apiReadFlights = new Map<string, Promise<unknown>>()
const apiReadCache = new Map<string, { expires: number; value: unknown }>()
const apiReadEpoch = new Map<string, number>()

function setApiSessionScope(scope: string) {
  if (scope === apiSessionScope) return
  apiSessionScope = scope
  apiReadFlights.clear()
  apiReadCache.clear()
  apiReadEpoch.clear()
}

function invalidateApiRead(path: string) {
  invalidateApiReads(path,apiSessionScope,window.location.origin,apiReadCache,apiReadFlights,apiReadEpoch)
}

function apiReadTtl(path: string) {
  if (path.startsWith('/api/v1/development-tasks')) return 1000
  if (path === '/api/release-notes') return 3000
  if (path === '/api/v1/deploy/status') return 1000
  if (path === '/api/v1/project-info') return 1000
  if (path === '/api/version') return 60000
  if (path === '/api/hostops/v1/agent-pool/capabilities') return 60000
  return 0
}

const TASK_PAGE_SIZE = 100
function taskPageUrl(order: string, offset = 0, generation?: string) {
  const query = new URLSearchParams({limit:String(TASK_PAGE_SIZE),offset:String(offset),order})
  if (generation) query.set('generation',generation)
  return '/api/v1/development-tasks?' + query.toString()
}

async function api<T>(path: string, init: RequestInit = {}, csrf?: string): Promise<T> {
  const headers = new Headers(init.headers)
  if (init.body) headers.set('Content-Type', 'application/json')
  if (csrf) headers.set('X-CSRF-Token', csrf)
  const method = (init.method ?? 'GET').toUpperCase()
  const key = `${window.location.origin}\0${apiSessionScope}\0${path}`
  if (method !== 'GET') {
    const invalidated = path === '/api/v1/project-info/refresh' ? '/api/v1/project-info' :
      path === '/api/v1/releases/accept' || path === '/api/v1/releases/reject' ? '/api/release-notes' :
      path.startsWith('/api/v1/development-tasks/') ? '/api/v1/development-tasks' : null
    if (invalidated) invalidateApiRead(invalidated)
  }
  const ttl = method === 'GET' && !init.signal ? apiReadTtl(path) : 0
  const readEpoch = apiReadEpoch.get(key) ?? 0
  if (ttl) {
    const cached = apiReadCache.get(key)
    if (cached && cached.expires > Date.now()) return cached.value as T
    const flight = apiReadFlights.get(key)
    if (flight) return flight as Promise<T>
  }
  const request = (async () => {
    const response = await fetch(path, { ...init, headers, credentials: 'same-origin', cache: 'no-store' })
    const data = await response.json().catch(() => null)
    if (!response.ok) {
      const message = typeof data?.detail === 'string' ? data.detail : `请求失败（${response.status}）`
      throw new ApiError(response.status, message)
    }
    if (ttl && (apiReadEpoch.get(key) ?? 0) === readEpoch) {
      apiReadCache.set(key, { expires: Date.now() + ttl, value: data })
    }
    return data as T
  })()
  if (!ttl) return request
  apiReadFlights.set(key, request)
  try { return await request }
  finally { if (apiReadFlights.get(key) === request) apiReadFlights.delete(key) }
}

const themeOptions = [{value:'light',label:'浅色'},{value:'dark',label:'深色'},{value:'system',label:'跟随系统'}]
type AppearanceProps = { preference:ThemePreference; onThemeChange:(value:ThemePreference)=>void }
function ThemeSelect({preference,onThemeChange}:AppearanceProps) {
  return <Select<ThemePreference> aria-label="界面主题" size="small" value={preference} onChange={onThemeChange} options={themeOptions} style={{width:104}}/>
}
function App({preference,onThemeChange}:AppearanceProps) {
  const [session, setSession] = useState<Session | null>(null)
  const sessionRef = useRef<Session | null>(session)
  sessionRef.current = session
  const [branding, setBranding] = useState<AppBranding>({ workspace_name: appName, reference_name: appName })
  const [helpOpen,setHelpOpen]=useState(false)
  const [helpSnapshot,setHelpSnapshot]=useState<VersionBoundGuide<NonNullable<ProjectInfo['operating_guide']>>|null>(null)
  const [helpError,setHelpError]=useState<string|null>(null)
  const [helpRetry,setHelpRetry]=useState(0)
  const [taskJump,setTaskJump]=useState<{key:string;sequence:number}|null>(null)
  const [density,setDensity]=useState<'compact'|'comfortable'>(()=>{try{return localStorage.getItem('foundation.ui.density')==='comfortable'?'comfortable':'compact'}catch{return 'compact'}})
  const [rememberTree,setRememberTree]=useState(()=>{try{return localStorage.getItem('foundation.ui.rememberTree')!=='false'}catch{return true}})
  const [reduceMotion,setReduceMotion]=useState(()=>{try{return localStorage.getItem('foundation.ui.reduceMotion')==='true'}catch{return false}})
  useEffect(()=>{document.documentElement.dataset.tableDensity=density;document.documentElement.dataset.reduceMotion=String(reduceMotion);try{localStorage.setItem('foundation.ui.density',density);localStorage.setItem('foundation.ui.rememberTree',String(rememberTree));localStorage.setItem('foundation.ui.reduceMotion',String(reduceMotion));if(!rememberTree)localStorage.removeItem(expandedKey)}catch{/* browser preference only */}},[density,rememberTree,reduceMotion])
  const [settingsTab, setSettingsTab] = useState<'branding' | 'password' | 'foundation' | 'appearance' | 'credentials'>('appearance')
  const [agentTab, setAgentTab] = useState('overview')
  const [capabilities, setCapabilities] = useState<AgentCapabilities | null>(null)
  const [settingsSaving, setSettingsSaving] = useState(false)
  const [brandingForm] = Form.useForm<AppBranding>()
  const [passwordForm] = Form.useForm<{current_password: string; new_password: string; confirm_password: string}>()
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [runningVersion, setRunningVersion] = useState<RunningVersion | null>(null)
  const [versionUnavailable, setVersionUnavailable] = useState(false)
  const [deployStatus, setDeployStatus] = useState<DeployStatus | null>(null)
  const [requestedPage, setPage] = useState<Page>(() =>
    window.location.hash === '#hostops' || /^\/hostops\/?$/.test(window.location.pathname) ? 'hostops' : 'workspace')
  const showHostOps = capabilities?.host_management === true || capabilities?.host_diagnostics === true
  const showGitHubBudget = capabilities?.application_agent === true || capabilities?.host_management === true
  const showApplications = capabilities?.host_management === true
  const activeAgentTab = (agentTab === 'project' && capabilities?.application_agent === true) || (agentTab === 'pool' && capabilities?.host_management === true) ? agentTab : 'overview'
  const page = (requestedPage === 'hostops' && !showHostOps) || (requestedPage === 'network' && !showGitHubBudget) || (requestedPage === 'applications' && !showApplications) ? 'workspace' : requestedPage
  const [records, setRecords] = useState<Feedback[]>([])
  const [feedbackOpen, setFeedbackOpen] = useState(false)
  const [draftId,setDraftId]=useState<number|null>(null)
  const [feedbackFilter,setFeedbackFilter]=useState('all')
  const [selectedFeedbackId, setSelectedFeedbackId] = useState<number | null>(null)
  const [feedbackLoading, setFeedbackLoading] = useState(false)
  const feedbackReadPending = useRef(false)
  const selectedFeedback = records.find(row => row.id === selectedFeedbackId)
  const issueSyncStatus = records.find(row => row.issue_state_stale)?.issue_sync_status
  const feedbackLabels: Record<string, string> = { suggestion: '需求 / 建议', bug: '问题反馈', acceptance: '验收意见' }
  const feedbackDate = (value?: string | null) => value ? new Date(value).toLocaleString('zh-CN', { hour12: false }) : '未记录'
  const [releaseHistory, setReleaseHistory] = useState<ReleaseHistory | null>(null)
  const [projectInfo, setProjectInfo] = useState<ProjectInfo | null>(null)
  const [developmentTasks, setDevelopmentTasks] = useState<TaskSnapshot | null>(null)
  const [taskPageOrder, setTaskPageOrder] = useState('number_desc')
  const [taskReadError,setTaskReadError]=useState(false)
  // A failed read must not leave the last snapshot eligible for current-candidate actions.
  const displayedTasks=taskReadError&&developmentTasks?{...developmentTasks,stale:true,pr_tracking:developmentTasks.pr_tracking?{...developmentTasks.pr_tracking,stale:true}:undefined}:developmentTasks
  const taskReadSequence=useRef(0)
  const taskAppliedSequence=useRef(0)
  function publishTaskPage(result:TaskSnapshot, append=false) {
    setDevelopmentTasks(previous=>{
      if(append){
        if(!previous||previous.generation!==result.generation||previous.page_order!==result.page_order)return previous??result
        const tasks=[...previous.tasks,...result.tasks]
        return {...result,tasks,next_offset:tasks.length,has_more:tasks.length<(result.total_tasks??tasks.length)}
      }
      if(previous&&previous.generation===result.generation&&previous.page_order===result.page_order&&previous.tasks.length>result.tasks.length){
        const tasks=[...result.tasks,...previous.tasks.slice(result.tasks.length)]
        return {...result,tasks,next_offset:tasks.length,has_more:tasks.length<(result.total_tasks??tasks.length)}
      }
      return result
    })
  }
  const [systemLogs, setSystemLogs] = useState<SystemLogs | null>(null)
  const [notificationUnread, setNotificationUnread] = useState(0)
  const operationRead = useRef<Record<string, number>>({})
  const [networkSnapshot, setNetworkSnapshot] = useState<NetworkSnapshot | null>(null)
  const [networkLoading, setNetworkLoading] = useState(false)
  const networkPolls = useRef(0)
  const [loadingOperations, setLoadingOperations] = useState<'releases' | 'logs' | 'tasks' | 'notifications' | 'network' | 'project' | null>(null)
  const [notice, setNotice] = useState<{ type: 'success' | 'error'; text: string } | null>(null)
  const [form] = Form.useForm<FeedbackInput>()
  const feedbackCategory = Form.useWatch('category', form)
  const feedbackVersionEnabled = Form.useWatch('version_enabled', form) ?? true
  const feedbackMessage = Form.useWatch('message', form)
  const autoTaskVersion = nextTaskVersion(runningVersion?.version)

  useEffect(() => {
    api<Session>('/api/session')
      .then(setSession)
      .catch(error => {
        if (error instanceof ApiError && error.status === 401) return
        setNotice({ type: 'error', text: '暂时无法验证登录状态，请刷新重试。' })
      })
      .finally(() => setLoading(false))
  }, [])

  const signedIn = session !== null
  useEffect(() => {
    setApiSessionScope(session?.csrf_token ?? 'anonymous')
  }, [session?.csrf_token])
  useEffect(()=>{
    if(!helpOpen||!session)return
    const controller=new AbortController()
    const signal=controller.signal
    setHelpSnapshot(null);setHelpError(null)
    void readVersionBoundGuide(
      ()=>api<RunningVersion>('/api/version',{signal}),
      async()=> (await api<ProjectInfo>('/api/v1/project-info',{signal})).operating_guide,
    ).then(result=>{if(!signal.aborted)setHelpSnapshot(result)})
      .catch(error=>{if(!signal.aborted)setHelpError(error instanceof Error?error.message:'读取使用帮助失败')})
    return()=>controller.abort()
  },[helpOpen,session,runningVersion?.running_sha,helpRetry])
  const currentHelp=helpSnapshot&&(!runningVersion||versionUnavailable||helpSnapshot.identity.running_sha===runningVersion.running_sha)?helpSnapshot:null
  useEffect(() => {
    if (!session) { setCapabilities(null); return }
    let active = true
    let pending: AbortController | undefined
    const refresh = () => {
      if (document.visibilityState !== 'visible' || pending) return
      const controller = new AbortController()
      pending = controller
      void api<AgentCapabilities>('/api/hostops/v1/agent-pool/capabilities', {signal: controller.signal})
        .then(data => { if (active && !controller.signal.aborted) setCapabilities(data) })
        .catch(error => {
          if (!active || controller.signal.aborted || (error instanceof DOMException && error.name === 'AbortError')) return
          setCapabilities(previous => ({
            host_management: previous?.host_management ?? false,
            application_agent: previous?.application_agent ?? false,
            host_diagnostics: previous?.host_diagnostics ?? false,
            ...previous,
            stale: true,
            sync_status: {
              ...previous?.sync_status,
              state: 'failed', stale: true, sanitized_error: 'CapabilitiesRequestFailed',
            },
          }))
        })
        .finally(() => { if (pending === controller) pending = undefined })
    }
    refresh()
    const timer = window.setInterval(refresh, 60000)
    window.addEventListener('focus', refresh)
    document.addEventListener('visibilitychange', refresh)
    return () => { active = false; pending?.abort(); window.clearInterval(timer); window.removeEventListener('focus', refresh); document.removeEventListener('visibilitychange', refresh) }
  }, [session])
  useEffect(() => {
    if (capabilities && !showHostOps && requestedPage === 'hostops') {
      setPage('workspace')
      if (window.location.hash === '#hostops' || /^\/hostops\/?$/.test(window.location.pathname)) {
        window.history.replaceState(null, '', '/' + window.location.search)
      }
    }
    if (capabilities && !showGitHubBudget && requestedPage === 'network') setPage('workspace')
    if (capabilities && !showApplications && requestedPage === 'applications') setPage('workspace')
  }, [capabilities, showHostOps, showGitHubBudget, showApplications, requestedPage])
  useEffect(() => {
    let active = true
    api<AppBranding>('/api/branding').then(data => { if(active) setBranding(data) }).catch(() => {})
    return () => { active = false }
  }, [])
  useEffect(() => {
    document.title = `${navigation.find(item => item.key === (page))?.label ?? '工作台'} · ${branding.reference_name}`
  }, [branding.reference_name, page])
  useEffect(() => {
    if (!signedIn) return
    let active = true
    async function readVersion() {
      if (document.visibilityState !== 'visible') return
      try {
        const data = await api<RunningVersion>('/api/version')
        if (active) {
          setRunningVersion(data)
          setVersionUnavailable(false)
        }
      } catch {
        if (active && !runningVersion) setVersionUnavailable(true)
      }
    }

    void readVersion()
    const timer = window.setInterval(() => void readVersion(), 60_000)
    window.addEventListener('focus', readVersion)
    document.addEventListener('visibilitychange', readVersion)
    return () => {
      active = false
      window.clearInterval(timer)
      window.removeEventListener('focus', readVersion)
      document.removeEventListener('visibilitychange', readVersion)
    }
  }, [signedIn, runningVersion])

  useEffect(() => {
    if (!signedIn) { setDeployStatus(null); return }
    let active = true
    let pending = false
    async function readDeployStatus() {
      if (document.visibilityState !== 'visible' || pending) return
      pending = true
      try {
        const result = await api<DeployStatus>('/api/v1/deploy/status')
        if (active) setDeployStatus(result)
      } catch {
        // Keep the last known state visible while a status read recovers.
      } finally { pending = false }
    }
    const activeUpdate = deployStatus?.locked || /^(update_fetch|update_started|update_candidate|update_dependencies|update_test_build|update_restarting)$/.test(deployStatus?.state ?? '')
    const timer = window.setInterval(() => void readDeployStatus(), activeUpdate ? 3000 : 30000)
    void readDeployStatus()
    window.addEventListener('focus', readDeployStatus)
    document.addEventListener('visibilitychange', readDeployStatus)
    return () => { active = false; window.clearInterval(timer); window.removeEventListener('focus', readDeployStatus); document.removeEventListener('visibilitychange', readDeployStatus) }
  }, [signedIn, deployStatus?.locked, deployStatus?.state])

  function showError(error: unknown) {
    if (error instanceof ApiError && error.status === 401 && session) {
      setHelpOpen(false)
      setSession(null)
      setRunningVersion(null)
      setVersionUnavailable(false)
      setRecords([])
      setSelectedFeedbackId(null)
      setFeedbackOpen(false)
      setReleaseHistory(null)
      setSystemLogs(null)
      setDevelopmentTasks(null)
      setProjectInfo(null)
    }
    setNotice({ type: 'error', text: error instanceof Error ? error.message : '请求失败，请重试。' })
  }

  async function login(values: { username: string; password: string }) {
    setBusy(true)
    setNotice(null)
    try {
      setSession(await api<Session>('/api/login', { method: 'POST', body: JSON.stringify(values) }))
    } catch (error) {
      showError(error)
    } finally {
      setBusy(false)
    }
  }

  async function saveBranding(values: AppBranding) {
    if (!session || settingsSaving) return
    setSettingsSaving(true)
    try {
      const result = await api<AppBranding>('/api/v1/account/settings',
        {method:'POST', body:JSON.stringify(values)}, session.csrf_token)
      setBranding(result)
      setNotice({type:'success',text:'工作台和引用名称已保存'})
    } catch(error) { showError(error) }
    finally { setSettingsSaving(false) }
  }

  async function changePassword(values: {current_password:string;new_password:string;confirm_password:string}) {
    if (!session || settingsSaving) return
    setSettingsSaving(true)
    try {
      await api('/api/v1/account/password',{method:'POST',body:JSON.stringify({
        current_password:values.current_password,new_password:values.new_password
      })},session.csrf_token)
      passwordForm.resetFields()
      setHelpOpen(false)
      setPage('workspace')
      setSettingsTab('appearance')
      setSession(null)
      setNotice({type:'success',text:'密码已修改，所有会话均已失效，请用新密码重新登录'})
    } catch(error) { showError(error) }
    finally { setSettingsSaving(false) }
  }

  async function logout() {
    setBusy(true)
    setNotice(null)
    try {
      await api('/api/logout', { method: 'POST' }, session?.csrf_token)
      setHelpOpen(false)
      passwordForm.resetFields()
      setSettingsTab('appearance')
      setSession(null)
      setRunningVersion(null)
      setVersionUnavailable(false)
      setRecords([])
      setSelectedFeedbackId(null)
      setFeedbackOpen(false)
      setReleaseHistory(null)
      setSystemLogs(null)
      setDevelopmentTasks(null)
      setProjectInfo(null)
      setPage('workspace')
    } catch (error) {
      showError(error)
    } finally {
      setBusy(false)
    }
  }

  async function loadFeedback() {
    if (feedbackReadPending.current || !session) return
    feedbackReadPending.current = true
    setFeedbackLoading(true)
    try {
      const result = await api<Feedback[]>('/api/v1/feedback')
      if (sessionRef.current?.csrf_token === session.csrf_token) setRecords(result)
    } catch (error) {
      showError(error)
    } finally {
      feedbackReadPending.current = false
      setFeedbackLoading(false)
    }
  }

  useEffect(() => {
    if (!session || page !== 'feedback') return
    let active = true
    const refresh = () => {
      if (active && document.visibilityState === 'visible') void loadFeedback()
    }
    refresh()
    const timer = window.setInterval(refresh, 15000)
    window.addEventListener('focus', refresh)
    document.addEventListener('visibilitychange', refresh)
    return () => {
      active = false
      window.clearInterval(timer)
      window.removeEventListener('focus', refresh)
      document.removeEventListener('visibilitychange', refresh)
    }
  }, [session, page])

  function openFeedbackDraft(row?:Feedback) {
    setDraftId(row?.id??null)
    form.setFieldsValue({category:row?.category??'suggestion',message:row?.message??'',task_name:row?.task_name??'',version_enabled:row?.version_enabled??true,screenshots:[],documents:[]})
    setFeedbackOpen(true)
  }
  async function saveFeedback(values:FeedbackInput, draft:boolean) {
    if(!session||busy)return
    setBusy(true);setNotice(null)
    try {
      const path=draft ? (draftId===null?'/api/v1/feedback/drafts':'/api/v1/feedback/drafts/'+draftId)
        : (draftId===null?'/api/v1/feedback':'/api/v1/feedback/drafts/'+draftId+'/submit')
      const payload=draft ? {category:values.category,message:values.message??'',task_name:values.task_name,version_enabled:values.version_enabled} : values
      const result=await api<Pick<Feedback,'id'|'status'>>(path,{method:draft&&draftId!==null?'PUT':'POST',body:JSON.stringify(payload)},session.csrf_token)
      const submittedName=String(values.task_name??'').trim()
      form.resetFields();setDraftId(null);setFeedbackOpen(false)
      setNotice({type:'success',text:draft?'草稿已保存，不会同步到代码平台。':`需求${submittedName?`「${submittedName}」`:''}已提交，等待同步到 Gitea。`})
      await loadFeedback()
    }catch(error){showError(error)}finally{setBusy(false)}
  }

  useEffect(() => {
    if (!signedIn) {setTaskReadError(false);return}
    let active = true
    let pending = false
    async function readTasks() {
      if (pending || document.visibilityState !== 'visible') return
      pending = true
      const sequence=++taskReadSequence.current
      try {
        const result = await api<TaskSnapshot>(taskPageUrl(taskPageOrder))
        if (active && sequence>taskAppliedSequence.current) {
          taskAppliedSequence.current=sequence
          publishTaskPage(result);setTaskReadError(false)
        }
      } catch {
        if(active && sequence>taskAppliedSequence.current) setTaskReadError(true)
      } finally { pending = false }
    }
    void readTasks()
    const timer=window.setInterval(()=>void readTasks(),page==='tasks'?15000:30000)
    window.addEventListener('focus', readTasks)
    document.addEventListener('visibilitychange', readTasks)
    return () => { active = false; window.clearInterval(timer); window.removeEventListener('focus', readTasks); document.removeEventListener('visibilitychange', readTasks) }
  }, [signedIn, page, taskPageOrder])

  useEffect(() => {
    if (!signedIn || page !== 'workspace') return
    let active = true
    let pending = false
    async function refreshOverview() {
      if (pending) return
      pending = true
      try {
        const [project, logs] = await Promise.allSettled([
          api<ProjectInfo>('/api/v1/project-info'),
          api<SystemLogs>('/api/v1/system-logs'),
        ])
        if (!active) return
        if (project.status === 'fulfilled') setProjectInfo(project.value)
        if (logs.status === 'fulfilled') setSystemLogs(logs.value)
      } finally { pending = false }
    }
    void refreshOverview()
    const refreshPending = ['queued','running'].includes(projectInfo?.refresh_status?.state ?? '')
    const timer = window.setInterval(() => void refreshOverview(), refreshPending ? 3000 : 30000)
    return () => { active = false; window.clearInterval(timer) }
  }, [signedIn, page, projectInfo?.refresh_status?.state])

  async function loadOperations(key: 'releases' | 'logs' | 'tasks' | 'notifications' | 'network' | 'project', refresh = false) {
    const generation = (operationRead.current[key] ?? 0) + 1
    operationRead.current[key] = generation
    const still = () => operationRead.current[key] === generation
    let taskSequence = 0
    setLoadingOperations(key)
    setNotice(null)
    try {
      if (key === 'releases') {
        const value = await api<ReleaseHistory>('/api/release-notes')
        if (!still()) return
        setReleaseHistory(value)
      }
      else if (key === 'logs') {
        const value = await api<SystemLogs>('/api/v1/system-logs')
        if (!still()) return
        setSystemLogs(value)
      }
      else if (key === 'network') {
        const value = await api<NetworkSnapshot>('/api/network/status')
        if (!still()) return
        setNetworkSnapshot(value)
      }
      else if (key === 'tasks') {
        taskSequence = ++taskReadSequence.current
        if (refresh && session && !(developmentTasks?.github_retry_at && developmentTasks.github_retry_at * 1000 > Date.now())) {
          await api('/api/v1/development-tasks/refresh', {method:'POST'}, session.csrf_token)
          if (!still() || taskSequence !== taskReadSequence.current) return
        }
        const result=await api<TaskSnapshot>(taskPageUrl(taskPageOrder))
        if (!still() || taskSequence !== taskReadSequence.current) return
        if(taskSequence>taskAppliedSequence.current){taskAppliedSequence.current=taskSequence;publishTaskPage(result);setTaskReadError(false)}
      }
      else {
        if (refresh && session) {
          await api('/api/v1/project-info/refresh', {method:'POST'}, session.csrf_token)
        }
        const value = await api<ProjectInfo>('/api/v1/project-info')
        if (!still()) return
        setProjectInfo(value)
      }
    } catch (error) {
      if (!still()) return
      if (key === 'tasks' && taskSequence === taskReadSequence.current && taskSequence > taskAppliedSequence.current) setTaskReadError(true)
      showError(error)
    } finally {
      if (!still()) return
      setLoadingOperations(current => current === key ? null : current)
    }
  }

  async function loadMoreTaskPage() {
    const current=developmentTasks
    if(!current?.has_more||!current.generation)return
    try {
      const offset=current.tasks.length
      const result=await api<TaskSnapshot>(taskPageUrl(current.page_order??taskPageOrder,offset,current.generation))
      publishTaskPage(result,true)
    } catch(error) {
      if(error instanceof ApiError&&error.status===409){
        try {
          const latest=await api<TaskSnapshot>(taskPageUrl(taskPageOrder))
          publishTaskPage(latest)
          setNotice({type:'error',text:'后台同步已发布新一代任务快照，列表已重置到最新数据；请继续加载历史页。'})
        } catch(readError) { showError(readError) }
      } else showError(error)
    }
  }

  const retestNetwork = async (body?: {target:string; mode:string; diagnosis?:boolean}) => {
    if (!session) return
    setNetworkLoading(true)
    networkPolls.current = 0
    try {
      setNetworkSnapshot(await api<NetworkSnapshot>('/api/network/retest', {method:'POST', body: body ? JSON.stringify(body) : undefined}, session.csrf_token))
    } catch (error) {
      showError(error)
    } finally {
      setNetworkLoading(false)
    }
  }
  const rollbackNetwork = async (ticket: string) => {
    if (!session) return
    setNetworkLoading(true)
    try {
      setNetworkSnapshot(await api<NetworkSnapshot>('/api/network/rollback?ticket=' + encodeURIComponent(ticket), {method:'POST'}, session.csrf_token))
    } catch (error) {
      showError(error)
    } finally {
      setNetworkLoading(false)
    }
  }
  useEffect(() => {
    if (page !== 'network' || !session) return
    const active = Boolean(networkSnapshot?.queue?.running || networkSnapshot?.queue?.pending)
    if (!active) {
      networkPolls.current = 0
      return
    }
    const timer = window.setInterval(() => {
      if (networkPolls.current >= 30) return
      networkPolls.current += 1
      void loadOperations('network')
    }, 3000)
    return () => window.clearInterval(timer)
  }, [page, session, networkSnapshot?.queue?.pending, networkSnapshot?.queue?.running])
  useEffect(() => {
    if (!session) return
    let active = true
    const refreshUnread = () => {
      void api<{unread?: number; available?: boolean}>('/api/notifications/stats')
        .then(value => { if (active && Number.isFinite(value.unread)) setNotificationUnread(value.unread as number) })
        .catch(() => {})
    }
    refreshUnread()
    const timer = window.setInterval(refreshUnread, 30000)
    return () => { active = false; window.clearInterval(timer) }
  }, [session])

  function navigate(key: Page) {
    if ((key === 'hostops' && !showHostOps) || (key === 'network' && !showGitHubBudget) || (key === 'applications' && !showApplications)) key = 'workspace'
    if (key !== 'hostops' && (window.location.hash === '#hostops' || /^\/hostops\/?$/.test(window.location.pathname))) {
      window.history.replaceState(null, '', '/' + window.location.search)
    }
    setPage(key)
    setTaskJump(null)
    if(key==='settings')brandingForm.setFieldsValue(branding)
    else passwordForm.resetFields()
    setHelpOpen(false)
    setFeedbackOpen(false)
    setSelectedFeedbackId(null)
    setNotice(null)
    if (key === 'feedback') void loadFeedback()
    if (key === 'releases' || key === 'logs' || key === 'tasks' || key === 'network') void loadOperations(key)
  }
  if (loading) return <div style={{ minHeight: '100vh', display: 'grid', placeItems: 'center' }}>正在验证登录状态…</div>
  if (!session) return <LoginPage brand={branding.reference_name} busy={busy} notice={notice} onLogin={login}
    themeControl={<ThemeSelect preference={preference} onThemeChange={onThemeChange}/>}/>

  return (
    <WorkspaceShell
      appName={branding.workspace_name}
      brandMark="应用"
      username={session.username}
      activePage={page}
      navigation={navigation.filter(item => (item.key !== 'hostops' || showHostOps) && (item.key !== 'network' || showGitHubBudget) && (item.key !== 'applications' || showApplications))}
      onNavigate={navigate}
      searchTasks={developmentTasks?.tasks??[]}
      searchStale={displayedTasks?.stale??true}
      searchIncomplete={developmentTasks?.has_more===true}
      onTaskSearch={key=>{navigate('tasks');setTaskJump({key,sequence:Date.now()})}}
      onLogout={logout}
      logoutDisabled={busy}
      onSettings={() => { setSettingsTab('appearance');navigate('settings') }}
      onProfile={() => { setSettingsTab('password');navigate('settings') }}
      onHelp={()=>{setHelpSnapshot(null);setHelpError(null);setHelpOpen(true)}}
      headerActions={<>
        <Badge count={notificationUnread} size="small" offset={[-2, 2]}>
          <Button size="small" type="text" icon={<BellOutlined />} aria-label={notificationUnread ? `通知中心，${notificationUnread} 条未读` : '通知中心'} onClick={() => navigate('notifications')} />
        </Badge>
        <ThemeSelect preference={preference} onThemeChange={onThemeChange}/>
        {deployStatus && <Popover trigger={['click']} title="更新及部署详情" content={deployStatus.event ? <Space direction="vertical" size={0}>
           <span>{new Date(deployStatus.event.at).toLocaleString()} · {deployStatus.event.sha.slice(0,8)}{deployStatus.locked ? ' · 更新锁占用' : ''}</span>
           {deployStatus.rollback_observer && rollbackObserverLabels[deployStatus.rollback_observer] &&
             <span>{rollbackObserverLabels[deployStatus.rollback_observer]}</span>}
           {deployStatus.automatic_deployment_replacement === 'disabled' &&
             <Space wrap>
               <span>自动替换已暂停。请提交失败 SHA、当前运行 SHA 和回滚结果，由仓库所有者复核并审批精确修复候选。</span>
               <Button type="link" onClick={() => {navigate('feedback');openFeedbackDraft()}}>提交回滚反馈</Button>
             </Space>}
           {deployStatus.event.detail && <span>原因：{fetchReasonLabels[deployStatus.event.detail] ?? '未分类'}</span>}
           {deployStatus.state === 'update_fetch_failed' && <span>本次更新检查失败，不等于已运行版本部署失败；当前运行 SHA：{deployStatus.running_sha.slice(0,8)}。更新器后续将重试。</span>}
           {deployStatus.last_successful_deployment && <span>最近成功部署：{new Date(deployStatus.last_successful_deployment.at).toLocaleString()} · {deployStatus.last_successful_deployment.sha.slice(0,8)}</span>}
         </Space> : '等待本机更新器回执'} overlayStyle={{maxWidth: 'min(440px, 90vw)'}}>
          <Button size="small" type="text" style={{maxWidth: 310, overflow: 'hidden', textOverflow: 'ellipsis', color: deployStatus.rollback_failed || /failed|held|unacknowledged|interrupted|mismatch/.test(deployStatus.state) ? 'var(--app-warning)' : deployStatus.state === 'update_ok' || deployStatus.state === 'update_no_change' ? 'var(--app-success)' : 'var(--app-muted)'}} aria-label="查看更新及部署详情">
            {deployStatus.rollback_failed ? '回滚后服务恢复未确认' : (deployLabels[deployStatus.state] || '更新状态待核实')}{deployStatus.event && ` · ${new Date(deployStatus.event.at).toLocaleString()} · ${deployStatus.event.sha.slice(0,8)}`}{deployStatus.locked ? ' · 更新中' : ''}
          </Button>
        </Popover>}
        {runningVersion && !versionUnavailable ? (
          <Tag color="blue" title={runningVersion.running_sha}>
            v{runningVersion.version}{runningVersion.running_sha !== 'unknown' && ` · ${runningVersion.running_sha.slice(0, 8)}`}
          </Tag>
        ) : <Tag>{versionUnavailable ? '版本暂不可用' : '读取版本中…'}</Tag>}
      </>}
    >
      {runningVersion && /^[0-9a-f]{40}$/.test(import.meta.env.VITE_BUILD_SHA ?? '') && runningVersion.running_sha !== import.meta.env.VITE_BUILD_SHA && <Alert type="warning" showIcon message="系统已更新，当前页面仍使用旧版前端" description="请先保存未提交内容，再刷新页面。系统不会自动丢弃表单。" action={<Button onClick={()=>{if(window.confirm('请确认已保存未提交内容，是否重新加载？'))window.location.reload()}}>重新加载</Button>} style={{marginBottom:16}}/>}
      {notice && <Alert type={notice.type} showIcon message={notice.text} style={{ marginBottom: 16 }} />}
      {taskReadError&&<Alert type="error" showIcon message="开发任务数据读取失败 · 已保留上次记录" description="系统将自动重试；当前记录可能不是最新。" style={{marginBottom:12}}/>}
      {page!=='tasks'&&developmentTasks?.active_refresh_status?.state==='failed'&&<Alert type="error" showIcon message="活跃任务同步失败" description={developmentTasks.active_refresh_status.reason??'原因未记录'} action={<Button size="small" onClick={()=>navigate('tasks')}>查看任务诊断</Button>} style={{marginBottom:12}}/>}
      {page!=='tasks'&&['failed','interrupted'].includes(developmentTasks?.refresh_status?.state??'')&&<Alert type="error" showIcon message="历史任务同步失败" description={developmentTasks?.refresh_status?.reason??'同步中断'} action={<Button size="small" onClick={()=>navigate('tasks')}>查看任务诊断</Button>} style={{marginBottom:12}}/>}

      <Drawer title="使用帮助" placement="right" width="min(460px,100vw)" open={helpOpen} onClose={()=>setHelpOpen(false)}>
        <Space direction="vertical" size="middle" style={{width:'100%'}}>
          {currentHelp?<><Typography.Text type="secondary">帮助读取版本：{currentHelp.identity.version} · SHA {currentHelp.identity.running_sha.slice(0,10)}</Typography.Text>{versionUnavailable&&<Alert type="warning" message="运行版本轮询暂不可用；下方内容仅对应上次核实的帮助版本。"/>}<Typography.Title level={4}>{currentHelp.guide.title}</Typography.Title><Typography.Paragraph>{currentHelp.guide.summary}</Typography.Paragraph>{currentHelp.guide.cautions.map((c,i)=><Alert key={i} type="warning" message={c}/>)}{currentHelp.guide.sections.map(section=><section key={section.id}><Typography.Title level={5}>{section.title}</Typography.Title><Typography.Paragraph>{section.summary}</Typography.Paragraph>{section.steps.map((step,i)=><div key={i}><Typography.Text strong>{i+1}. {step.title}</Typography.Text><Typography.Paragraph>{step.detail}</Typography.Paragraph>{step.check&&<Typography.Paragraph type="secondary">验收依据：{step.check}</Typography.Paragraph>}{step.caution&&<Alert type="warning" message={step.caution}/>}</div>)}</section>)}</>:<Alert showIcon type={helpError?'warning':'info'} message={helpError?'使用帮助读取失败':'正在核对运行版本与帮助内容'} description={helpError??'不使用旧缓存或示例指南冒充当前运行版本。'} action={helpError?<Button size="small" onClick={()=>{setHelpError(null);setHelpRetry(n=>n+1)}}>重试</Button>:undefined}/>}
        </Space>
      </Drawer>
      {page === 'settings' ? (<section className="foundation-settings-page" aria-label="系统设置">
        <header className="foundation-page-head"><div><span className="foundation-eyebrow">PREFERENCES / 系统配置</span><h1>系统设置</h1><p>统一管理外观、账号和基座升级。</p></div></header>
        <div className="foundation-settings-grid">
          <nav className="foundation-settings-nav" aria-label="设置导航">
            {([{key:'appearance',label:'外观与主题',icon:<SunOutlined/>},{key:'branding',label:'名称设置',icon:<SettingOutlined/>},{key:'password',label:'账户与安全',icon:<UserOutlined/>},{key:'credentials',label:'可信凭据',icon:<SettingOutlined/>},{key:'foundation',label:'基座升级',icon:<HistoryOutlined/>}] as const).map(item=><button type="button" key={item.key} className={settingsTab===item.key?'is-selected':''} aria-current={settingsTab===item.key?'page':undefined} onClick={()=>{if(settingsTab==='password'&&item.key!=='password')passwordForm.resetFields();if(item.key==='branding')brandingForm.setFieldsValue(branding);setSettingsTab(item.key);if(item.key==='foundation')void loadOperations('project')}}>{item.icon}{item.label}</button>)}
          </nav>
          <div className="foundation-settings-content">
        {settingsTab === 'appearance' ? <><Card title="外观主题"><Typography.Paragraph type="secondary">温润的表面、细腻高光与明确的信息层级。</Typography.Paragraph><div className="foundation-theme-previews">{themeOptions.map(option=><button type="button" key={option.value} className={'foundation-theme-option'+(preference===option.value?' is-selected':'')} aria-pressed={preference===option.value} onClick={()=>onThemeChange(option.value as ThemePreference)}><span className={'foundation-mini-ui '+option.value}><i/><span><i/><i/></span></span><span className="foundation-theme-label">{option.label}{preference===option.value&&<CheckOutlined/>}</span></button>)}</div></Card><Card title="显示与交互" style={{marginTop:14}}>
<div className="foundation-setting-row"><div><strong>表格密度</strong><p>紧凑适合业务表格，舒适适合阅读。</p></div><Space.Compact><Button aria-pressed={density==='compact'} type={density==='compact'?'primary':'default'} onClick={()=>setDensity('compact')}>紧凑</Button><Button aria-pressed={density==='comfortable'} type={density==='comfortable'?'primary':'default'} onClick={()=>setDensity('comfortable')}>舒适</Button></Space.Compact></div>
<div className="foundation-setting-row"><div><strong>保留展开状态</strong><p>刷新后恢复任务树展开状态。</p></div><Switch aria-label="保留展开状态" checked={rememberTree} onChange={setRememberTree}/></div>
<div className="foundation-setting-row"><div><strong>减少动效</strong><p>降低界面切换动画。</p></div><Switch aria-label="减少动效" checked={reduceMotion} onChange={setReduceMotion}/></div>
<div className="foundation-setting-row"><div><strong>恢复表格默认列宽</strong><p>仅重置本地界面偏好。</p></div><Button onClick={()=>{try{localStorage.removeItem(widthsKey);setNotice({type:'success',text:'已恢复任务树默认列宽'})}catch{setNotice({type:'error',text:'浏览器未允许修改本地偏好'})}}}>恢复默认</Button></div>
</Card></> : settingsTab === 'branding' ? <Card title="名称设置"><Form form={brandingForm} layout="vertical" onFinish={saveBranding}>
          <Form.Item name="workspace_name" label="工作台名称" rules={[{required:true,whitespace:true,max:80}]}><Input maxLength={80}/></Form.Item>
          <Form.Item name="reference_name" label="引用名称（浏览器 Title）" rules={[{required:true,whitespace:true,max:80}]}><Input maxLength={80}/></Form.Item>
          <Button type="primary" htmlType="submit" loading={settingsSaving}>保存</Button>
        </Form></Card> : settingsTab === 'foundation' ? <FoundationVersionPanel info={projectInfo?.foundation_version} repositoryUrl={projectInfo?.repository_url} refreshState={projectInfo?.refresh_status?.state} loading={loadingOperations === 'project'} onRefresh={() => void loadOperations('project', true)} /> : settingsTab === 'credentials' ? <Space direction="vertical" size="middle" style={{width:'100%'}}>
          <Card title="可信凭据"><Alert type="info" showIcon message="独立可信入口未接入本页" description="秘密只在独立可信入口经标准输入进入受保护服务。本页不提供录入、粘贴或上传。"/>
            <Descriptions style={{marginTop:12}} size="small" column={1} items={credentialEntry().slots.map(slot => ({key:slot.slot, label:slot.label, children:'未知'}))}/>
            <Typography.Paragraph type="secondary" style={{marginBottom:0}}>槽位代次、来源和校验状态未从维护服务投影到这个站点，所以保持未知。</Typography.Paragraph>
          </Card>
          <Card title="质量证据"><Alert type={qualityEvidence(capabilities?.host_management).state === 'linked' ? 'info' : 'warning'} showIcon message={qualityEvidence(capabilities?.host_management).state === 'linked' ? '可打开宿主证据' : '质量证据未知'} description={qualityEvidence(capabilities?.host_management).detail}/>
            {capabilities?.host_management === true && <Button style={{marginTop:12}} onClick={() => navigate('hostops')}>打开宿主机管理</Button>}
          </Card>
        </Space> : <Card title="账户与安全"><Form form={passwordForm} layout="vertical" onFinish={changePassword}>
          <Form.Item name="current_password" label="当前密码" rules={[{required:true}]}><Input.Password autoComplete="current-password"/></Form.Item>
          <Form.Item name="new_password" label="新密码（至少12位）" rules={[{required:true,min:12,max:256}]}><Input.Password autoComplete="new-password"/></Form.Item>
          <Form.Item name="confirm_password" label="确认新密码" dependencies={['new_password']}
            rules={[{required:true},({getFieldValue})=>({validator(_,value) {
              return value === getFieldValue('new_password') ? Promise.resolve() : Promise.reject(new Error('两次密码不一致'))
            }})]}><Input.Password autoComplete="new-password"/></Form.Item>
          <Alert type="warning" showIcon message="修改成功后，所有设备需要重新登录" style={{marginBottom:12}}/>
          <Button type="primary" htmlType="submit" loading={settingsSaving}>确认修改密码</Button>
        </Form></Card>}

          </div>
        </div>
      </section>) : page === 'workspace' ? (
        <Space direction="vertical" size="middle" style={{width:'100%'}}>
          <WorkbenchPage embedded onOpenTasks={()=>navigate('tasks')} {...overviewEvidence(displayedTasks,deployStatus,systemLogs?.events ?? null)} metrics={workspaceDisplayMetrics(developmentTasks)} snapshotAt={developmentTasks?.synced_at} snapshotStale={displayedTasks?.stale ?? true} project={projectInfo} running={versionUnavailable ? null : runningVersion} versions={{running: versionUnavailable ? null : runningVersion?.version}} />
          <Space wrap><Button onClick={() => void loadOperations('tasks', true)} loading={loadingOperations === 'tasks'} disabled={Boolean(developmentTasks?.github_retry_at && developmentTasks.github_retry_at * 1000 > Date.now())}>刷新任务数据</Button><Button type="primary" onClick={() => navigate('tasks')}>开发任务</Button><Button onClick={() => {navigate('feedback');openFeedbackDraft()}}>提交需求</Button><Button onClick={() => navigate('releases')}>更新记录</Button></Space>
        </Space>
      ) : page === 'tasks' ? (
        <Space direction="vertical" size="middle" style={{width:'100%'}}>
        <DevelopmentTasksPage data={displayedTasks} loading={loadingOperations === 'tasks'} rememberTree={rememberTree} taskJump={taskJump} onNewRequirement={()=>{navigate('feedback');openFeedbackDraft()}}
          onLoadMore={loadMoreTaskPage} onPageOrderChange={setTaskPageOrder}
          onRefresh={() => void loadOperations('tasks', true)} failureApi={{
            detail: (number,head,base,signal)=>api('/api/v1/pr-actions/failure-detail?'+new URLSearchParams({number:String(number),head,base}).toString(),{signal}),
            retry: (number,head,base)=>api('/api/v1/pr-actions/retry-receipt',{method:'POST',body:JSON.stringify({number,head,base})},session.csrf_token),
          }}
          onRequestRepair={async (number, head, base) => {
            if (!session) throw new Error('请先登录')
            const result = await api<{url: string; created: boolean}>('/api/v1/pr-conflicts/repair',
              {method:'POST',body:JSON.stringify({number,head,base})}, session.csrf_token)
            await loadOperations('tasks')
            return result
          }}
          onReleaseDraft={async (number, head) => {
            if (!session) throw new Error('请先登录')
            await api('/api/v1/pr-drafts/release', { method: 'POST', body: JSON.stringify({ number, head }) }, session.csrf_token)
            setNotice({ type: 'success', text: `PR #${number} 已解除 Draft，等待当前基线的 Gitea Actions 精确候选验证及自动合并。` })
            await loadOperations('tasks')
          }} />
        </Space>
      ) : page === 'releases' ? (
        <ReleasePage data={releaseHistory} loading={loadingOperations === 'releases'} onRefresh={() => void loadOperations('releases')}
          onReject={async (sha,version,reason,screenshots)=>{
            await api('/api/v1/releases/reject',{method:'POST',body:JSON.stringify({sha,version,reason,screenshots})},session.csrf_token)
            await loadOperations('releases')
          }}
          onAccept={async (sha, version) => {
            const result = await api<AcceptanceSubmission>('/api/v1/releases/accept', { method: 'POST', body: JSON.stringify({ sha, version }) }, session.csrf_token)
            await loadOperations('releases')
            return result
          }} />
      ) : page === 'agents' ? (
        <Space direction="vertical" size="middle" style={{width:'100%'}}>
          <header className="foundation-page-head"><span className="foundation-eyebrow">AGENT POOL / 执行资源</span><h1>Agent 管理</h1><p>会话、任务、能力与额度统一展示。</p></header>
          <Tabs activeKey={activeAgentTab} onChange={setAgentTab} items={[
            {key:'overview', label:'运行概览', children:activeAgentTab === 'overview' ? <Space direction="vertical" size="middle" style={{width:'100%'}}>
          {!capabilities || capabilities.stale || capabilities.available === false ? <Alert type="warning" message="Agent 权限状态暂不可用" description={<>{capabilities?.sync_status?.sanitized_error ? `原因：${capabilities.sync_status.sanitized_error}。` : ''}保留最近有效快照；后台同步恢复后会自动更新。{capabilities?.sync_status?.last_success_at ? ` 最近成功同步：${new Date(capabilities.sync_status.last_success_at).toLocaleString('zh-CN',{hour12:false})}。` : ''}</>}/> : <Descriptions column={1} size="small">
            <Descriptions.Item label="当前应用 Agent 访问权限">{capabilities.application_agent ? '已配置 · 实际连接见下方' : '未获确认或不可用'}</Descriptions.Item>
            <Descriptions.Item label="宿主管理权限">{capabilities.host_management ? '已配置' : '未获确认或不可用'}</Descriptions.Item>
          </Descriptions>}
          {capabilities?.application_agent === true ? <><AgentProjectStatus load={signal => api('/api/hostops/v1/agent-pool/project', {signal})}/>
            <SessionHistory api={{
              list: signal => api('/api/sessions', {signal}),
              takeover: execution => api('/api/sessions/takeover?execution=' + execution, {method:'POST'}, session.csrf_token),
            }}/></> :
            <Alert type="warning" showIcon message="暂无可读取的当前应用执行记录" description="宿主服务安装或隔离试运行成功，不代表本 Web 应用已获授权。未授权的其他项目和全局运行数据不会在此显示。"/>}
        </Space> : null},
            ...(capabilities?.application_agent === true ? [{key:'project', label:'本应用执行', children:activeAgentTab === 'project' ? capabilities?.application_agent === true && <AgentPool key="project" api={{
          project: signal => api('/api/hostops/v1/agent-pool/project', {signal}),
          act: change => api('/api/hostops/v1/agent-pool/project', {method:'POST', body:JSON.stringify(change)}, session.csrf_token),
        }} /> : null}] : []),
            ...(capabilities?.host_management === true ? [{key:'pool', label:'资源池', children:activeAgentTab === 'pool' ? <AgentPool key="pool" api={{
          pool: signal => api('/api/hostops/v1/agent-pool', {signal}),
          save: change => api('/api/hostops/v1/agent-pool',{method:'POST',body:JSON.stringify(change)},session.csrf_token),
        }} /> : null}] : []),
          ]}/>
        </Space>
      ) : page === 'notifications' ? (
        <NotificationCenter api={api} csrf={session.csrf_token} onNavigate={key => navigate(key as Page)} onUnreadChange={setNotificationUnread} />
      ) : page === 'network' ? (
        <Space direction="vertical" size="middle" style={{width:'100%'}}>
          <div className="workspace-page-heading"><Typography.Title level={3}>网络管理</Typography.Title><Typography.Text type="secondary">当前已接入的 代码平台 API 额度与调用诊断</Typography.Text></div>
          <Card title="代码平台 API">{(capabilities?.application_agent || capabilities?.host_management) && <GitHubBudget
          key={capabilities.host_management ? 'controller' : 'application'}
          load={signal => api('/api/hostops/v1/agent-pool/github-budget', {signal})}/>}</Card>
          {networkSnapshot?.clash && <Alert type="info" showIcon message="节点切换不在本页" description={`${networkSnapshot.clash.reason} 当前监听：${networkSnapshot.clash.state ?? '未知'}。`} />}
          <Card title="真实探测矩阵" extra={<Space wrap>
            <Typography.Text type="secondary">{networkSnapshot?.latest?.observed_at ? `代理 ${networkSnapshot.latest.proxy ?? '未配置'} · ${new Date(networkSnapshot.latest.observed_at*1000).toLocaleString('zh-CN',{hour12:false})}` : '尚无完整快照'}</Typography.Text>
            {networkSnapshot?.freshness === 'fresh' && <Tag color="success">快照有效</Tag>}
            {networkSnapshot?.freshness === 'expired' && <Tag color="warning">快照已过期</Tag>}
            {(networkSnapshot?.queue?.running || networkSnapshot?.queue?.pending) ? <Tag>复测队列 {networkSnapshot.queue?.pending ?? 0}</Tag> : null}
            <Button size="small" onClick={()=>void loadOperations('network')}>刷新</Button>
            <Button size="small" loading={networkLoading} onClick={()=>void retestNetwork()}>复测</Button>
            <Button size="small" onClick={()=>void retestNetwork({target:'git', mode:'direct', diagnosis:true})}>Git 只读直连</Button>
            {networkSnapshot?.queue?.tickets?.some(ticket => !ticket.started && ticket.kind === 'retest' && !ticket.automatic) && <Button size="small" onClick={()=>void rollbackNetwork(networkSnapshot.queue!.tickets.find(ticket => !ticket.started && ticket.kind === 'retest' && !ticket.automatic)!.id)}>撤回未开始的复测</Button>}
          </Space>}>
            {!networkSnapshot?.latest ? <Empty description="尚无快照。刷新只读取上次结果，复测会入队。" image={Empty.PRESENTED_IMAGE_SIMPLE}/>
            : <Table size="small" pagination={false} dataSource={Object.entries(networkSnapshot.latest.targets).map(([name, probe]) => ({key:name, name, ...probe}))}
              columns={[
                {title:'目标', dataIndex:'name', width:150},
                {title:'消费方', dataIndex:'consumer', width:100},
                {title:'模式', dataIndex:'mode', width:90, render:(mode:string)=><Tag>{mode==='proxy'?'代理':mode==='direct'?'直连':mode==='observe'?'观察':'未知'}</Tag>},
                {title:'状态', dataIndex:'state', width:110, render:(state:string)=><Tag color={{ok:'success',tls:'error',timeout:'warning',http:'warning',dns:'error',refused:'error',failed:'error',unavailable:'default',unknown:'default'}[state] ?? 'default'}>{state}</Tag>},
                {title:'分类', dataIndex:'classification', width:110, render:(value?:string)=><Tag>{value ?? '未知'}</Tag>},
                {title:'延迟 ms', dataIndex:'latency_ms', width:90},
                {title:'证据', render:(_, probe)=><Typography.Text type="secondary">{probe.diagnosis ? '只读诊断 · ' : ''}{probe.tool ? (probe.code !== undefined && probe.code !== null ? `exit ${probe.code}` : (probe.detail ?? '')) : (probe.code !== undefined && probe.code !== null ? `HTTP ${probe.code}` : (probe.detail ?? ''))}</Typography.Text>},
              ]}/>}
            {networkSnapshot && networkSnapshot.history.length > 1 && <Typography.Paragraph type="secondary" style={{marginTop:12, marginBottom:0}}>
              近 {networkSnapshot.history.length} 次摘要：{networkSnapshot.history.slice(-8).map(entry => `${new Date(entry.at*1000).toLocaleTimeString('zh-CN',{hour12:false})}·${Object.values(entry.summary).filter(state => state !== 'ok').length}异常`).join(' → ')}
            </Typography.Paragraph>}
            {networkSnapshot?.alerts && networkSnapshot.alerts.length > 0 && <Typography.Paragraph type="secondary" style={{marginTop:8, marginBottom:0}}>
              最近告警：{networkSnapshot.alerts.slice(-5).map(item => `${item.target}·${item.reason}`).join('，')}。通知投递：{networkSnapshot.notification && networkSnapshot.notification !== 'unknown' ? networkSnapshot.notification : '未知'}。
            </Typography.Paragraph>}
            {networkSnapshot?.actions?.filter(action => !action.enabled).map(action => <Typography.Paragraph key={action.id} type="secondary" style={{marginTop:4, marginBottom:0}}>{action.reason}</Typography.Paragraph>)}
          </Card>
          {networkSnapshot?.registry && <Card title="探测注册表" size="small"><Table size="small" pagination={false} rowKey="id" dataSource={networkSnapshot.registry} columns={[
            {title:'目标', dataIndex:'id', width:140},
            {title:'种类', dataIndex:'kind', width:120},
            {title:'消费方', dataIndex:'consumer', width:120},
            {title:'模式', dataIndex:'modes', render:(modes:string[])=>modes.map(mode => mode==='proxy'?'代理':mode==='direct'?'直连':'观察').join(' / ')},
            {title:'直连', dataIndex:'direct', render:(value?:string)=>value==='diagnosis'?'仅显式只读诊断':'—'},
          ]}/></Card>}
        </Space>
      ) : page === 'applications' ? (
        <Space direction="vertical" size="middle" style={{width:'100%'}}>
          <header className="foundation-page-head"><span className="foundation-eyebrow">APPLICATIONS / 应用</span><h1>应用管理</h1><p>搜索、状态和详情使用当前授权接口里的应用、仓库、环境和授权实例。域名或版本没有返回时显示未采集。</p></header>
          {showApplications && <AgentPool section="applications" api={{
            pool: signal => api('/api/hostops/v1/agent-pool', {signal}),
            save: change => api('/api/hostops/v1/agent-pool', {method:'POST', body:JSON.stringify(change)}, session.csrf_token),
            lifecycleSummary: (project, environment, generation) => api('/api/hostops/v1/agent-pool/lifecycle-summary?' + new URLSearchParams({project, environment, registration_generation: String(generation)})),
          }} />}
        </Space>
      ) : page === 'hostops' ? (
        <HostOpsPage canManage={capabilities?.host_management === true} load={signal => api('/api/hostops/v1/hosts', {signal})} resources={signal => api('/api/hostops/v1/resources', {signal})} serviceApi={{
          list: signal=>api('/api/hostops/v1/local-services',{signal}),
          logs: (id,signal)=>api('/api/hostops/v1/local-services/'+encodeURIComponent(id)+'/logs',{signal}),
          action: (id,action)=>api('/api/hostops/v1/local-services/'+encodeURIComponent(id)+'/action',{method:'POST',body:JSON.stringify({action})},session.csrf_token),
        }} evidenceApi={{policy:signal=>api('/api/hostops/v1/policy',{signal}),modules:signal=>api('/api/hostops/v1/modules',{signal})}} taskApi={{
          list: signal => api('/api/hostops/v1/tasks',{signal}),
          create: input => api('/api/hostops/v1/tasks',{method:'POST',body:JSON.stringify(input)},session.csrf_token),
          detail: (id,signal) => api('/api/hostops/v1/tasks/'+encodeURIComponent(id),{signal}),
          cancel: id => api('/api/hostops/v1/tasks/'+encodeURIComponent(id)+'/cancel',{method:'POST'},session.csrf_token),
        }} />
      ) : page === 'logs' ? (
        <SystemLogPage data={systemLogs} loading={loadingOperations === 'logs'} onRefresh={() => void loadOperations('logs')} onOpenTasks={()=>navigate('tasks')} />
      ) : page === 'modules' ? (
        <ModuleNav load={signal => api('/api/modules', {signal})} />
      ) : (
        <Space direction="vertical" size="middle" style={{ width: '100%' }}>
          <Card title="需求管理" extra={<Space wrap>
            <Button onClick={() => void loadFeedback()} loading={feedbackLoading}>刷新状态</Button>
            <Button type="primary" onClick={() => openFeedbackDraft()}>新建需求</Button>
          </Space>}>
            <Typography.Paragraph type="secondary">一条反馈、一条交付链。点击详情查看提交 → 领取 → 开发 → 测试 → 合并 → 部署 → 验收的真实证据和任务执行状态。</Typography.Paragraph>
            {records.some(row=>row.issue_state_stale)&&<Alert type="warning" showIcon message="Issue 状态同步异常" description={<span>列表保留上次有效状态；后台恢复后会自动更新，不会把缺失状态判断为已关闭或已验收。最近成功：{feedbackDate(issueSyncStatus?.last_success_at)}；最近尝试：{feedbackDate(issueSyncStatus?.last_attempt_at)}；最近失败：{feedbackDate(issueSyncStatus?.last_failure_at)}；连续失败：{issueSyncStatus?.consecutive_failures??0} 次；原因：{issueSyncStatus?.sanitized_error??'未记录'}；下次重试：{feedbackDate(issueSyncStatus?.next_retry_at)}。</span>} style={{marginBottom:12}}/>}
            <Space style={{marginBottom:12}}><Select value={feedbackFilter} onChange={setFeedbackFilter} options={[{value:'all',label:'全部需求'},{value:'draft',label:'草稿'},{value:'submitted',label:'已提交'}]}/></Space>
            <Table<Feedback> rowKey="id" size="small" dataSource={records.filter(row=>feedbackFilter==='all'||(feedbackFilter==='draft'?row.status==='draft':row.status!=='draft'))} loading={feedbackLoading}
              scroll={{ x: 1200 }} pagination={{ pageSize: 15, showSizeChanger: true }} columns={[
                { title: '任务名称', key: 'task', width: 240, render: (_, row) =>
                  <Space direction="vertical" size={2}>
                    <Button type="link" style={{ padding: 0, maxWidth: '100%', overflow: 'hidden', textOverflow: 'ellipsis', textAlign: 'left', display: 'block', fontWeight: 600 }} onClick={() => row.status==='draft'?openFeedbackDraft(row):setSelectedFeedbackId(row.id)}>{row.task_name || '未命名任务'}</Button>
                    <Space size={4} wrap><Tag color={row.version?'blue':'default'}>{row.version ? 'V'+row.version : '临时任务'}</Tag>{row.documents?.length ? <Tag>{row.documents.length} 个文档</Tag> : null}<Typography.Text type="secondary" style={{fontSize:12}}>#{row.id}</Typography.Text></Space>
                  </Space> },
                { title: '需求内容', dataIndex: 'message', ellipsis: true, render: (message: string, row) =>
                  <Typography.Text style={{whiteSpace:'normal'}}>{plainMarkdownSnippet(message).slice(0,120)}</Typography.Text> },
                { title: '当前交付阶段', key: 'phase', width: 190, render: (_, row) =>
                  <Space direction="vertical" size={0}><FeedbackStatus row={row} /><Typography.Text type="secondary" style={{fontSize:12}}>{
                    deliveryPhaseText({phase_text: row.phase_text, current_stage: row.delivery?.current_stage, steps: row.delivery?.steps})
                  }</Typography.Text></Space> },
                { title: '执行情况', key: 'executor', width: 220, render: (_, row) =>
                  <Space direction="vertical" size={0}>
                    {row.executor_label ? <Typography.Text>{row.executor_label}</Typography.Text> : <>
                    <Typography.Text>{row.developer_agent ?? (row.developer_actor ? '账号: '+row.developer_actor : '负责人未关联')}</Typography.Text>
                    <Typography.Text type="secondary" style={{fontSize:12}}>{row.delivery?.executor.running === true ? '执行中（有心跳）' :
                      row.delivery?.executor.running === false ? '当前未执行' : '未接通执行器状态'}</Typography.Text>
                    </>}
                  </Space> },
                { title: '下次触发', key: 'next-run', width: 175, render: (_, row) =>
                  <Typography.Text type="secondary">{row.next_trigger_label ?? (row.delivery?.executor.next_run_at ?
                    feedbackDate(row.delivery.executor.next_run_at) : '未取得调度回执')}</Typography.Text> },
                { title: 'Issue', key: 'issue', width: 160, render: (_, row) => {
                  const href = safeForgeUrl(row.issue_url)
                  if (row.issue_label) return <Typography.Text type="secondary">{row.issue_label}</Typography.Text>
                  return row.github_issue_number
                    ? (href ? <a href={href} target="_blank" rel="noopener noreferrer">Issue #{row.github_issue_number}</a> : <Typography.Text>Issue #{row.github_issue_number}</Typography.Text>)
                    : <Typography.Text type="secondary">{row.status==='draft'?'未提交':'待同步'}</Typography.Text>
                } },
                { title: '操作', key: 'action', width: 100, render: (_, row) =>
                  row.status==='draft'?<Button type="link" onClick={()=>openFeedbackDraft(row)}>编辑草稿</Button>:<Button type="link" onClick={() => setSelectedFeedbackId(row.id)}>查看链路</Button> },
              ]} />
          </Card>
          <Modal title={draftId===null?"提交需求":"编辑需求草稿"} open={feedbackOpen} onCancel={() => { if (!busy) setFeedbackOpen(false) }} footer={null} width="min(560px,100vw)">
            <Form form={form} layout="vertical" onFinish={values=>void saveFeedback(values,false)} initialValues={{ category: 'suggestion', version_enabled: true, screenshots: [], documents: [] }}>
              <Form.Item name="category" label="类型" rules={[{ required: true }]}>
                <Select options={[
                  { label: '需求 / 建议', value: 'suggestion' },
                  { label: '问题反馈', value: 'bug' },
                  { label: '验收意见', value: 'acceptance' },
                ]} />
              </Form.Item>
              <Form.Item name="task_name" label="任务名称" rules={feedbackCategory==='acceptance'?[]:[{ required: true, whitespace: true, message: '请输入便于识别的任务名称' }, { max: 160 }]}>
                <Input maxLength={160} showCount placeholder="例如：开发任务页增加任务名称与版本分流；后续任务/PR 均显示该名称" />
              </Form.Item>
              <Form.Item name="version_enabled" label="版本号" valuePropName="checked" tooltip="启用后按当前运行版本自动生成下一小版本；关闭后归入「临时任务」">
                <Switch checkedChildren="启用版本号" unCheckedChildren="临时任务" />
              </Form.Item>
              {feedbackVersionEnabled ? <Form.Item label="自动版本">
                <Space wrap><Tag color="blue">{autoTaskVersion ? 'V'+autoTaskVersion : '提交时按当前运行版本生成'}</Tag><Typography.Text type="secondary">当前运行版本 {runningVersion?.version ? 'v'+runningVersion.version : '读取中'}，提交时服务端再次核对</Typography.Text></Space>
              </Form.Item> : <Alert type="info" showIcon message="临时任务" description="不启用版本号：该需求会归入「临时任务」分组，后续任务与 PR 使用任务名称显示。" />}
              <Tabs items={[
                { key: 'edit', label: '编辑 Markdown', children: <Form.Item name="message" label="需求内容（支持 Markdown）" rules={[{ required: true, whitespace: true, min: 5, max: 12000 }]}>
                  <Input.TextArea rows={8} maxLength={12000} showCount placeholder="支持 Markdown：# 标题、**加粗**、- 列表、`代码`、[链接](https://...)；图片、架构 PDF 和原型 HTML 请通过下方附件上传，请勿填写密码或密钥" />
                </Form.Item> },
                { key: 'preview', label: '预览', children: <Card size="small"><MarkdownPreview text={String(feedbackMessage ?? '')} /></Card> },
              ]} />
              <Form.Item name="screenshots" label="图片附件（最多9张，正式提交时保存）">
                <ScreenshotPicker />
              </Form.Item>
              <Form.Item name="documents" label="开发文档（PDF 架构设计或原型 HTML，最多 3 个，正式提交时保存）">
                <DocumentPicker disabled={busy} />
              </Form.Item>
              <Space style={{ display: 'flex', justifyContent: 'flex-end' }}>
                <Button disabled={busy} onClick={() => setFeedbackOpen(false)}>取消</Button>
                <Button disabled={busy} onClick={()=>void saveFeedback(form.getFieldsValue(),true)}>保存草稿</Button>
                <Button type="primary" htmlType="submit" loading={busy}>提交需求</Button>
              </Space>
            </Form>
          </Modal>
          <Drawer width="min(520px,100vw)" title={selectedFeedback ? (selectedFeedback.task_name || '未命名任务') + ' · #' + selectedFeedback.id : '反馈详情'}
            open={selectedFeedbackId !== null} onClose={() => setSelectedFeedbackId(null)}
            extra={<Button loading={feedbackLoading} onClick={() => void loadFeedback()}>刷新状态</Button>}>
            {selectedFeedback ? <Space direction="vertical" size="middle" style={{ width: '100%' }}>
              <FeedbackDelivery delivery={selectedFeedback.delivery} issueBase={issueCollection(selectedFeedback.issue_url) ?? (basePreview ? null : githubIssues)} />
              <Card size="small" title="需求内容（Markdown）"><MarkdownPreview text={selectedFeedback.message} /></Card>
              <Card size="small" title="开发文档">
                {selectedFeedback.documents?.length ? <Space direction="vertical" style={{width:'100%'}}>
                  {selectedFeedback.documents.map(doc => {
                    const href = /^\/api\/v1\/development-documents\/feedback\/[0-9a-f]{1,40}\/[0-9a-f]{32}$/.test(doc.url) ? doc.url : ''
                    const label = `${doc.name}（${doc.kind === 'pdf' ? 'PDF' : 'HTML'}，${Math.max(1, Math.ceil(doc.bytes / 1024))} KB）`
                    const handoff = doc.handoff === 'complete'
                      ? '全文已保存，提取出的文本可以放进提示词。'
                      : doc.handoff === 'excerpt'
                        ? '全文已保存。提示词只有共享 12KB 摘录，不是全文。'
                        : doc.handoff === 'no_text'
                          ? '全文已保存。这个 PDF 没有可提取的文本层，提示词里没有正文。'
                          : '文件已登记，交接状态还没有核对。'
                    return <div key={doc.id}>
                      {href ? <a href={href} download={doc.name}>{label}</a> : <Typography.Text>{label}</Typography.Text>}
                      <Typography.Text type="secondary" style={{display:'block'}}>{handoff}</Typography.Text>
                    </div>
                  })}
                </Space> : <Typography.Text type="secondary">未附带开发文档</Typography.Text>}
              </Card>
              <Descriptions bordered size="small" column={1} items={[
                { key: 'task', label: '任务名称', children: selectedFeedback.task_name || '未命名任务' },
                { key: 'version', label: '版本', children: selectedFeedback.version ? 'V'+selectedFeedback.version : '临时任务' },
                { key: 'category', label: '反馈类别', children: feedbackLabels[selectedFeedback.category] ?? selectedFeedback.category },
                { key: 'created', label: '提交时间', children: feedbackDate(selectedFeedback.created_at) },
                { key: 'synced', label: '同步时间', children: feedbackDate(selectedFeedback.synced_at) },
                { key: 'claimed', label: '领取任务时间', children: feedbackDate(selectedFeedback.claimed_at) },
                { key: 'started', label: '开发开始时间', children: feedbackDate(selectedFeedback.development_started_at) },
                { key: 'finished', label: '开发结束时间', children: feedbackDate(selectedFeedback.development_finished_at) },
                { key: 'submitted', label: '开发提交时间', children: feedbackDate(selectedFeedback.development_submitted_at) },
                { key: 'overall', label: '整体状态', children: <FeedbackStatus row={selectedFeedback} /> },
                { key: 'refreshed', label: '开发状态最近同步', children: feedbackDate(selectedFeedback.progress_synced_at) },
                { key: 'sha', label: '交付提交 SHA', children: selectedFeedback.delivered_sha ? <Typography.Text copyable style={{ overflowWrap: 'anywhere' }}>{selectedFeedback.delivered_sha}</Typography.Text> : '未记录' },
                { key: 'pr', label: '关联 PR', children: selectedFeedback.developer_pr ? (safeForgeUrl(selectedFeedback.pr_url) ? <a href={safeForgeUrl(selectedFeedback.pr_url)} target="_blank" rel="noopener noreferrer">PR #{selectedFeedback.developer_pr}</a> : <>PR #{selectedFeedback.developer_pr}</>) : '未记录' },
                { key: 'status', label: '同步状态', children: selectedFeedback.status === 'synced' && selectedFeedback.github_issue_number ? <Tag color="success">已同步</Tag> : <Tag>待同步</Tag> },
                { key: 'issue', label: '关联 Issue', children: selectedFeedback.github_issue_number
                  ? (safeForgeUrl(selectedFeedback.issue_url)
                    ? <a href={safeForgeUrl(selectedFeedback.issue_url)} target="_blank" rel="noopener noreferrer">查看 Issue #{selectedFeedback.github_issue_number}</a>
                    : <>Issue #{selectedFeedback.github_issue_number}</>)
                  : '尚未同步' },
              ]} />
              <Card size="small" title="你的意见"><Typography.Paragraph style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', marginBottom: 0 }}>{selectedFeedback.message}</Typography.Paragraph></Card>
              <Card size="small" title="开发处理结果">
                {selectedFeedback.developer_reply ? <Typography.Paragraph style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', marginBottom: 0 }}>{selectedFeedback.developer_reply}</Typography.Paragraph> : <Typography.Text type="secondary">尚无已同步的开发回复。已同步不代表已完成。</Typography.Text>}
                {selectedFeedback.progress_stale && <Alert type="warning" showIcon message="开发状态尚未刷新，请稍后重试" style={{ marginTop: 12 }} />}
              </Card>
            </Space> : <Empty description="该反馈暂不在当前列表中，请刷新状态" />}
          </Drawer>
        </Space>
      )}
    </WorkspaceShell>
  )
}

function ThemedApp() {
  const [preference,setPreference] = useState<ThemePreference>(() => {
    try {return parseTheme(localStorage.getItem(themeStorageKey))} catch {return 'system'}
  })
  const [systemDark,setSystemDark] = useState(()=>window.matchMedia('(prefers-color-scheme: dark)').matches)
  useEffect(()=>{
    const media=window.matchMedia('(prefers-color-scheme: dark)')
    const change=()=>setSystemDark(media.matches)
    media.addEventListener('change',change);change()
    return ()=>media.removeEventListener('change',change)
  },[])
  const mode=resolveTheme(preference,systemDark)
  useEffect(()=>{
    document.documentElement.dataset.appearance=mode
    document.documentElement.style.colorScheme=mode
  },[mode])
  function onThemeChange(value:ThemePreference) {
    setPreference(value)
    try {localStorage.setItem(themeStorageKey,value)} catch { /* preference remains active for this session */ }
  }
  const palette=getWorkspaceTheme(mode)
  return <ConfigProvider locale={zhCN} theme={{
    algorithm: mode === 'dark' ? theme.darkAlgorithm : theme.defaultAlgorithm,
    token:palette.token, components:palette.components,
  }}><App preference={preference} onThemeChange={onThemeChange}/></ConfigProvider>
}
createRoot(document.getElementById('root')!).render(<React.StrictMode><ThemedApp/></React.StrictMode>)
