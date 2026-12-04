import {
  CheckCircleOutlined,
  CodeOutlined,
  ExclamationCircleOutlined,
  HistoryOutlined,
  HomeOutlined,
  ReadOutlined,
  SyncOutlined,
  ThunderboltOutlined,
  ClockCircleOutlined,
  RightOutlined,
} from '@ant-design/icons'
import type { ComponentType } from 'react'
import type { ProjectInfo } from '../../ProjectInfoPage'
import { LIGHT_NAV, METRICS } from './content.ts'
import {
  healthText,
  metricText,
  progressParts,
  readHeader,
  versionText,
  type RunningVersionFacts,
  type WorkbenchActivity,
  type WorkbenchHealth,
  type WorkbenchMetrics,
  type WorkbenchTrendPoint,
  type WorkbenchVersions,
} from './facts.ts'
import './workbench.css'

const NAV_ICONS: Record<(typeof LIGHT_NAV)[number]['key'], ComponentType> = {
  workspace: HomeOutlined,
  guide: ReadOutlined,
  tasks: CodeOutlined,
  releases: HistoryOutlined,
  diagnostics: ThunderboltOutlined,
}

const METRIC_ICONS: Record<(typeof METRICS)[number]['key'], ComponentType> = {
  tasks: CodeOutlined,
  active: SyncOutlined,
  review: ReadOutlined,
  done: CheckCircleOutlined,
  blocked: ExclamationCircleOutlined,
}

export function WorkbenchPage({
  project,
  embedded = false,
  loading = false,
  username,
  running,
  metrics,
  trend,
  health,
  activity,
  versions,
  snapshotAt,
  snapshotStale = false,
  onOpenTasks,
}: {
  project: ProjectInfo | null
  embedded?: boolean
  loading?: boolean
  username?: string | null
  running?: RunningVersionFacts | null
  metrics?: WorkbenchMetrics | null
  trend?: WorkbenchTrendPoint[] | null
  health?: WorkbenchHealth | null
  activity?: WorkbenchActivity[] | null
  versions?: WorkbenchVersions | null
  snapshotAt?: string | null
  snapshotStale?: boolean
  onOpenTasks?: () => void
}) {
  const header = readHeader(project, running)
  const user = typeof username === 'string' && username.trim() ? username.trim() : '未记录'
  const progress = progressParts(metrics)
  const version = versionText(versions)
  const points = trend?.filter(point => point.label.trim()) ?? []
  const events = activity?.filter(item => item.text.trim()) ?? []
  const chart = chartPath(points)
  if(embedded)return <div className="foundation-overview" data-shell="embedded">
    <header className="foundation-page-head foundation-overview-head"><div><span className="foundation-eyebrow">CONTROL CENTER / 概览</span><h1>工作空间总览</h1><p>宿主、Agent 与交付流水线的统一视图。</p></div>{onOpenTasks&&<button type="button" className="foundation-primary-action" onClick={onOpenTasks}>查看开发任务 <RightOutlined/></button>}</header>
    {snapshotStale&&<div className="foundation-overview-warning" role="status">任务同步异常或已过期，{snapshotAt?'以下为上次成功同步的缓存：'+new Date(snapshotAt).toLocaleString('zh-CN',{hour12:false}):'尚无可用缓存'}。</div>}
    <section className="task-kpis" aria-label="关键指标">{([{key:'tasks',label:'全部任务',tone:'todo',icon:CodeOutlined,detail:'工作空间 · 同步记录'},{key:'active',label:'正在进行',tone:'active',icon:ThunderboltOutlined,detail:'开发 / 测试'},{key:'review',label:'等待验收',tone:'review',icon:ClockCircleOutlined,detail:'需要业务确认'},{key:'blocked',label:'异常 / 受阻',tone:'blocked',icon:ExclamationCircleOutlined,detail:'需要处理'}] as const).map(item=>{const Icon=item.icon;const value=metricText(metrics,item.key);return <article className={'task-kpi task-tone-'+item.tone} key={item.key}><span className="task-stat-label"><span>{item.label}</span><span className="task-stat-icon"><Icon/></span></span><strong>{value==='未记录'?'—':value.padStart(2,'0')}</strong><span className="task-stat-detail">{item.detail}</span></article>})}</section>
    <div className="foundation-overview-grid"><section className="foundation-overview-card" aria-label="系统健康"><h2>系统健康</h2><p>依据实际同步与运行回执</p>{(['github','macci','deploy','public'] as const).map(key=>{const row=healthText(health,key);return <div className="foundation-setting-row" key={key}><span>{row.label}</span><span className={'foundation-health-state is-'+row.state}>{row.text}</span></div>})}</section><section className="foundation-overview-card" aria-label="近期交付"><h2>近期交付</h2><p>开发、测试、回执</p>{events.length?events.map((item,i)=><div className="foundation-activity-line" key={i}><span className="foundation-activity-icon"><HistoryOutlined/></span><div><strong title={item.text}>{item.text}</strong><small>{item.at}</small></div></div>):<p className="foundation-overview-empty">未记录</p>}</section></div>
    <section className="foundation-overview-card" aria-label="交付流水线"><div className="foundation-overview-head"><div><h2>交付流水线</h2><p>点击开发任务查看真实交付记录，不代表阶段已完成。</p></div>{onOpenTasks&&<button type="button" className="foundation-secondary-action" onClick={onOpenTasks}>查看流程 <RightOutlined/></button>}</div><div className="foundation-pipeline">{['需求','开发','测试','合并','部署','验收'].map((item,i)=><span key={item}>{i>0&&<RightOutlined/>}<b>{item}</b></span>)}</div><div className="foundation-version-line"><span>运行版本：{version.running}</span><span>候选版本：{version.candidate}</span><span>上次发布：{version.publishedAt}</span><span>已完成：{metricText(metrics,'done')}</span></div></section>
  </div>
  return <div className="v2-board" data-shell={embedded ? "embedded" : "unwired"}>
    {!embedded && <header className="v2-board-top">
      <div className="v2-board-brand"><strong>基座验收中心</strong><span>Web App Init Base Env</span></div>
      <div className="v2-board-version"><span>当前版本</span><strong>{header.version}</strong><span>SHA {header.sha}</span></div>
      <span className="v2-board-user">{user}</span>
    </header>}
    <div className="v2-board-body">
      {!embedded && <nav className="v2-board-nav" aria-label="工作台预览导航">
        {LIGHT_NAV.map(item => {
          const Icon = NAV_ICONS[item.key]
          const current = item.key === 'workspace'
          return <div key={item.key} className={current ? 'is-current' : ''} aria-current={current ? 'page' : undefined}><Icon aria-hidden="true" /><span>{item.label}</span></div>
        })}
        <p>浅色导航预览，尚未接入现有壳。</p>
      </nav>}
      <div className="v2-board-main">
        {loading && !project ? <div className="v2-board-loading" aria-busy="true">正在读取工作台</div> : <>
          <header className="v2-board-heading">
            <h1>工作台</h1>
            <p>系统运行总览、开发交付进度、版本状态与关键指标一目了然</p>
          </header>
          {snapshotStale && <div role="status" style={{padding:12,background:'#fffbe6',border:'1px solid #ffe58f',borderRadius:8}}>任务同步异常或已过期，{snapshotAt ? '以下为上次成功同步的缓存：'+new Date(snapshotAt).toLocaleString('zh-CN',{hour12:false}) : '尚无可用缓存'}。请查看系统健康或刷新任务。</div>}
          <section className="v2-board-metrics" aria-label="关键指标">
            {METRICS.map(item => {
              const Icon = METRIC_ICONS[item.key]
              return <article key={item.key} className={'tone-' + item.tone}><Icon aria-hidden="true" /><span>{item.label}</span><strong>{metricText(metrics, item.key)}</strong></article>
            })}
          </section>
          <div className="v2-board-mid">
            <section className="v2-board-card" aria-label="开发交付进度">
              <h2>开发交付进度</h2>
              <div className="v2-board-progress">
                <div className="v2-board-ring" style={progress ? { background: ringGradient(metrics) } : undefined}><b>{progress ? progress.percent + '%' : '未记录'}</b></div>
                <ul>
                  <li><i className="tone-success" />已完成 {metricText(metrics, 'done')}</li>
                  <li><i className="tone-brand" />进行中 {metricText(metrics, 'active')}</li>
                  <li><i className="tone-warning" />待验收 {metricText(metrics, 'review')}</li>
                  <li><i className="tone-danger" />阻塞 {metricText(metrics, 'blocked')}</li>
                </ul>
              </div>
            </section>
            {chart && <section className="v2-board-card" aria-label="最近7天任务趋势">
              <h2>最近7天任务趋势</h2>
              <div className="v2-board-legend"><span>新增任务</span><span>完成任务</span></div>
              {chart ? <svg className="v2-board-trend" viewBox="0 0 320 120" role="img" aria-label="任务趋势">{chart}</svg> : null}
            </section>}
          </div>
          <div className="v2-board-bottom">
            <section className="v2-board-card" aria-label="版本状态">
              <h2>版本状态</h2>
              <p><span>运行版本</span><strong>{version.running}</strong></p>
              <p><span>候选版本</span><strong>{version.candidate}</strong><em>{version.candidateState}</em></p>
              <p><span>上次发布</span><strong>{version.publishedAt}</strong></p>
            </section>
            <section className="v2-board-card" aria-label="系统健康">
              <h2>系统健康</h2>
              <ul className="v2-board-health">
                {(['github', 'macci', 'deploy', 'public'] as const).map(key => {
                  const row = healthText(health, key)
                  return <li key={key} className={'is-' + row.state}><span>{row.label}</span><strong>{row.text}</strong></li>
                })}
              </ul>
            </section>
            <section className="v2-board-card" aria-label="最近动态">
              <h2>最近动态</h2>
              {events.length ? <ul className="v2-board-activity">{events.map(item => <li key={item.at + item.text}><span>{item.at}</span><strong>{item.text}</strong></li>)}</ul> : <p className="v2-board-empty">未记录</p>}
            </section>
          </div>
        </>}
      </div>
    </div>
  </div>
}

function ringGradient(metrics: WorkbenchMetrics | null | undefined) {
  const done = metrics?.done ?? 0
  const active = metrics?.active ?? 0
  const review = metrics?.review ?? 0
  const blocked = metrics?.blocked ?? 0
  const total = done + active + review + blocked
  if (total <= 0) return undefined
  const stops = [
    ['#16a34a', done],
    ['#1677ff', active],
    ['#d97706', review],
    ['#dc2626', blocked],
  ] as const
  let cursor = 0
  const parts = stops.filter(([, value]) => value > 0).map(([color, value]) => {
    const start = cursor / total * 100
    cursor += value
    return `${color} ${start}% ${cursor / total * 100}%`
  })
  return `conic-gradient(${parts.join(',')})`
}

function chartPath(points: WorkbenchTrendPoint[]) {
  const usable = points.filter(point => typeof point.created === 'number' && typeof point.finished === 'number')
  if (usable.length < 2) return null
  const max = Math.max(1, ...usable.flatMap(point => [point.created ?? 0, point.finished ?? 0]))
  const line = (pick: (point: WorkbenchTrendPoint) => number) => usable.map((point, index) => {
    const x = usable.length === 1 ? 16 : 16 + index * (288 / (usable.length - 1))
    const y = 104 - ((pick(point) / max) * 80)
    return `${index === 0 ? 'M' : 'L'}${x.toFixed(1)} ${y.toFixed(1)}`
  }).join(' ')
  return <>
    <path d={line(point => point.created ?? 0)} className="is-created" />
    <path d={line(point => point.finished ?? 0)} className="is-finished" />
  </>
}
