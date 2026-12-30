import { useEffect, useRef, useState, type ReactNode } from 'react'
import { DashboardOutlined, DatabaseOutlined, HddOutlined, CheckCircleOutlined, ReloadOutlined, LineChartOutlined, ClockCircleOutlined, WifiOutlined } from '@ant-design/icons'
import { Alert, Button, Card, Descriptions, Drawer, Empty, Flex, Progress, Space, Table, Tabs, Tag, Typography } from 'antd'
import { capabilityLabel, hostState, nextResourceView, resourceCards, serviceCounts, serviceState } from './hostops-view.mjs'
import './hostops.css'
import { HostOpsTasks } from './HostOpsTasks'
import type { TaskApi } from './HostOpsTasks'
import { HostOpsPolicy, HostOpsModules } from './HostOpsEvidence'
import type { EvidenceApi } from './HostOpsEvidence'
import { HostServiceConsole } from './HostServiceConsole'
import type { LocalServiceApi } from './HostServiceConsole'

type Disk = { total_bytes: number; used_bytes: number; free_bytes: number }
type Service = { service_id: string; state: string; last_exit_code?: number | null }
type Snapshot = { system: string; architecture: string; disk: Disk | null; services: Service[]; capabilities: string[] }
type Host = { host_id: string; state: string; age_seconds?: number; snapshot: Snapshot | null }
type HostResponse = { hosts: Host[] }
const resourceIcons: Record<string, ReactNode> = {
  'CPU 使用率': <DashboardOutlined/>, '内存使用': <DatabaseOutlined/>, '磁盘剩余': <HddOutlined/>,
  '系统负载': <LineChartOutlined/>, '运行时间': <ClockCircleOutlined/>, '网络速率': <WifiOutlined/>,
}
const serviceNames: Record<string,string> = {
  'macci.runner':'旧测试执行器（已停用）', 'macci.preview':'Preview 合并协调器',
  'macci.publish':'Main 发布协调器', 'macci.receipts':'部署状态回执（不含 CI 测试）', 'panel.merge':'Panel 合并协调器',
}

export function HostOpsPage({load,resources,taskApi,evidenceApi,serviceApi,canManage}: {load: (signal: AbortSignal) => Promise<HostResponse>; resources: (signal: AbortSignal) => Promise<unknown>; taskApi:TaskApi;evidenceApi:EvidenceApi;serviceApi:LocalServiceApi;canManage:boolean}) {
  const loader = useRef(load)
  loader.current = load
  const resourceLoader = useRef(resources)
  resourceLoader.current = resources
  const controller = useRef<AbortController | null>(null)
  const resourceController = useRef<AbortController | null>(null)
  const [hosts,setHosts] = useState<Host[]>([])
  const [error,setError] = useState('')
  const [loading,setLoading] = useState(true)
  const [lastRead,setLastRead] = useState<number | null>(null)
  const [resourceView,setResourceView] = useState(() => resourceCards(null))
  const [resourceError,setResourceError] = useState('')
  const [selectedTab,setTab] = useState('overview')
  const [selectedService,setSelectedService]=useState<{hostId:string;serviceId:string}|null>(null)
  const tab = canManage ? selectedTab : 'overview'
  async function refresh() {
    if (controller.current) return
    const request = new AbortController()
    controller.current = request
    setLoading(true)
    try {
      const result = await loader.current(request.signal)
      if (request.signal.aborted) return
      setHosts(result.hosts)
      setLastRead(Date.now())
      setError('')
    } catch (e) {
      if (!request.signal.aborted) {
        setHosts([])
        setSelectedService(null)
        setLastRead(null)
        const status = typeof e === 'object' && e !== null && 'status' in e ? e.status : null
        setError(status === 503 ? 'HostOps 尚未启用或配置不完整' : status === 401 ? '登录已失效，请重新登录' : '无法读取宿主状态，请检查连接后重试')
      }
    } finally {
      if (controller.current === request) {
        controller.current = null
        if (!request.signal.aborted) setLoading(false)
      }
    }
  }
  async function refreshResources() {
    if (resourceController.current) return
    const request = new AbortController()
    resourceController.current = request
    try {
      const sample = await resourceLoader.current(request.signal)
      if (request.signal.aborted) return
      setResourceView(nextResourceView(null, {sample}))
      setResourceError('')
    } catch (e) {
      if (!request.signal.aborted) {
        const message = e instanceof Error && e.message ? e.message : '请求失败'
        setResourceError(message)
        setResourceView(current => nextResourceView(current, {error: message}))
      }
    } finally {
      if (resourceController.current === request) resourceController.current = null
    }
  }
  useEffect(() => {
    void refresh()
    const timer = window.setInterval(() => void refresh(), 15000)
    return () => {
      window.clearInterval(timer)
      controller.current?.abort()
      controller.current = null
    }
  }, [])
  useEffect(() => {
    void refreshResources()
    const timer = window.setInterval(() => void refreshResources(), 5000)
    return () => {
      window.clearInterval(timer)
      resourceController.current?.abort()
      resourceController.current = null
    }
  }, [])
  const host = hosts[0]
  const state = hostState(host?.state)
  const snapshot = host?.snapshot
  const counts = serviceCounts(snapshot?.services)
  const detailHost=hosts.find(h=>h.host_id===selectedService?.hostId)
  const detailService=detailHost?.snapshot?.services.find(s=>s.service_id===selectedService?.serviceId)
  const serviceTable = <Table<Service> size="small" rowKey="service_id" pagination={false}
    dataSource={snapshot?.services ?? []} scroll={{x:480}}
    locale={{emptyText:<Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无宿主服务回执"/>}}
    columns={[
      {title:'服务名称',dataIndex:'service_id',render:(id:string)=>serviceNames[id] ?? id},
      {title:'状态',dataIndex:'state',render:(value:string)=>{const s=serviceState(value);return <Tag color={s.color}>{s.label}</Tag>}},
      {title:'最近退出码',dataIndex:'last_exit_code',render:(value:number|null|undefined)=>value ?? '未上报'},
      {title:'操作',width:88,render:(_,row)=><Button size="small" onClick={()=>host&&setSelectedService({hostId:host.host_id,serviceId:row.service_id})}>详情</Button>},
    ]}/>
  const unavailable = (title:string, description:string) => <Card title={title}><Alert type="info" showIcon message="功能尚未开放" description={description}/></Card>
  return <Flex vertical gap="middle">
    <Flex align="center" justify="space-between" wrap="wrap" gap={12}>
      <div className="foundation-page-head" style={{marginBottom:0}}><span className="foundation-eyebrow">HOSTOPS / 宿主资源</span><h1>宿主机管理</h1><p>查看服务、资源与诊断，不混淆实际授权。</p></div>
      <Space wrap><Tag color={state.color}>{state.label}</Tag><Button icon={<ReloadOutlined/>} onClick={()=>void refresh()} loading={loading}>刷新诊断</Button></Space>
    </Flex>
    {error && <Alert type="warning" showIcon message={error}/>}
    {!canManage && <Alert type="info" showIcon message="当前仅可查看宿主状态，受控运维需要宿主管理授权"/>}
    <Tabs activeKey={tab} onChange={setTab} items={[
      {key:'overview',label:'运行概览',children:<Flex vertical gap="middle">
        {host?.state === 'stale' && <Alert type="warning" showIcon message="心跳已过期，下列数据为历史快照，并非当前运行证据"/>}
        {resourceError && <Alert type="warning" showIcon message={resourceError}/>}
        <div className="task-kpis foundation-host-metrics">
          {[
            ...resourceView.cards.map(card => ({...card, icon: resourceIcons[card.label]})),
            {label:'服务状态', value: counts ? <Flex gap={12} wrap="wrap">
              <div><strong>{counts.running}</strong><span className="task-stat-detail">运行中</span></div>
              <div><strong>{counts.idle}</strong><span className="task-stat-detail">正常空闲</span></div>
              <div><strong>{counts.abnormal}</strong><span className="task-stat-detail">异常</span></div>
            </Flex> : '未上报', percent: null, failed: false, icon:<CheckCircleOutlined/>, detail:'按服务回执统计'},
          ].map(item=><article key={item.label} className={item.failed ? 'task-kpi task-tone-todo host-resource-failed' : 'task-kpi task-tone-todo'}><span className="task-stat-label"><span>{item.label}</span><span className="task-stat-icon">{item.icon}</span></span>{typeof item.value === 'string' ? <strong>{item.value}</strong> : item.value}{item.percent != null && <Progress percent={item.percent} size="small"/>}<span className={item.failed ? 'task-stat-detail host-resource-detail' : 'task-stat-detail'}>{item.detail}{item.label==='服务状态' && host?.state==='stale'?' · 历史快照':''}</span></article>)}
        </div>
        <Typography.Text type="secondary">最后采集：{resourceView.observedAt ? new Date(resourceView.observedAt).toLocaleString('zh-CN',{hour12:false}) : '尚未完成'} · {resourceView.note} · 每 5 秒刷新{resourceView.expired ? ' · 已过期' : ''}</Typography.Text>
        <Card size="small" title="宿主连接与系统环境">
          <Flex vertical gap={8}>
            <Space wrap><Typography.Text strong>{host?.host_id??'未连接'}</Typography.Text><Tag color={state.color}>{state.label}</Tag><Typography.Text>{snapshot?.system??'系统未上报'} · {snapshot?.architecture??'架构未上报'}</Typography.Text><Typography.Text type="secondary">心跳年龄：{host?.age_seconds==null?'未上报':host.age_seconds+' 秒'}</Typography.Text></Space>
            <Space wrap>
              <Typography.Text>本机 IP：{resourceView.localIp}</Typography.Text>
              <Typography.Text>公网 IP（出口）：{resourceView.publicIp}</Typography.Text>
            </Space>
          </Flex>
        </Card>
        <Card size="small" title="宿主服务" extra={canManage && <Button type="link" onClick={()=>setTab('services')}>查看服务清单、执行与日志</Button>}>{serviceTable}</Card>
        <Card size="small" title="Agent 能力"><Space wrap>{snapshot?.capabilities.length ? snapshot.capabilities.map(c=><Tag key={c}>{capabilityLabel(c)}</Tag>) : '暂无能力上报'}</Space></Card>
      </Flex>},
      {key:'terminal',label:'远程终端',children:tab==='terminal'?<HostOpsTasks api={taskApi} host={host?.host_id} online={host?.state==='online'} mode="terminal"/>:null},
      {key:'services',label:'服务管理',children:tab==='services'?<HostServiceConsole api={serviceApi}/>:null},
      {key:'upgrade',label:'模块升级',children:tab==='upgrade'?<HostOpsModules api={evidenceApi}/>:null},
      {key:'records',label:'执行记录',children:tab==='records'?<HostOpsTasks api={taskApi} host={host?.host_id} online={host?.state==='online'} mode="records"/>:null},
      {key:'security',label:'安全授权',children:tab==='security'?<HostOpsPolicy api={evidenceApi}/>:null},
    ].filter(item => canManage || item.key === 'overview')}/>
    <Drawer title="服务详情 · 只读诊断" width="min(460px,100vw)" open={selectedService!==null} onClose={()=>setSelectedService(null)}>
      {detailHost&&detailService?<Flex vertical gap="middle">{detailHost.state!=='online'&&<Alert type="warning" message="当前宿主未确认在线，以下为历史或未知状态。"/>}<Typography.Title level={4}>{serviceNames[detailService.service_id]??detailService.service_id}</Typography.Title><Descriptions bordered column={1} size="small" items={[{key:'host',label:'宿主',children:detailHost.host_id},{key:'service',label:'服务 ID',children:detailService.service_id},{key:'state',label:'回执状态',children:serviceState(detailService.state).label},{key:'exit',label:'最近退出码',children:detailService.last_exit_code??'未上报'},{key:'identity',label:'运行身份',children:'未上报'},{key:'heartbeat',label:'宿主心跳年龄',children:detailHost.age_seconds==null?'未上报':detailHost.age_seconds+' 秒'}]}/><Typography.Text type="secondary">此处仅显示宿主实际回执，不推断服务进程身份或独立心跳。{canManage?'受控操作与日志请使用服务管理。':'当前没有宿主运维权限。'}</Typography.Text>{canManage&&<Button onClick={()=>{setSelectedService(null);setTab('services')}}>打开服务管理</Button>}</Flex>:<Empty description="该宿主或服务回执已不在当前快照"/>}
    </Drawer>
    <Typography.Text type="secondary">最近读取：{lastRead === null ? '未取得数据' : new Date(lastRead).toLocaleString('zh-CN',{hour12:false})} · 每15秒刷新一次</Typography.Text>
  </Flex>
}

function DescriptionsSafe({state,host}:{state:string;host?:string}) {
  return <Space direction="vertical"><Typography.Text>宿主：{host ?? '未配置或未连接'}</Typography.Text><Typography.Text>连接状态：{state}</Typography.Text><Typography.Text type="secondary">当前能力仅限只读诊断。</Typography.Text></Space>
}
