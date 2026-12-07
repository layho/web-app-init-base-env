import { useEffect, useRef, useState } from 'react'
import { Alert, Button, Card, Drawer, Empty, Flex, Popconfirm, Space, Table, Tag, Typography } from 'antd'
import { serviceState } from './hostops-view.mjs'

type Action = 'run' | 'restart'
type Service = {service_id:string;name:string;duty?:string;label:string;state:string;pid?:number|null;runs?:number|null;last_exit_code?:number|null;interval_seconds?:number|null;last_log_at?:string|null;action?:Action|null;action_reason?:string|null;failure_reason?:string|null}
type Event = {at:string;code:string;sha:string;detail?:string}
type Logs = {service_id:string;sources:{name:string;modified_at:string;lines:string[];omitted:number}[];events:Event[]}
type Inventory = {services:Service[];observed_at:string;enabled:boolean}
export type LocalServiceApi = {
  list:(signal:AbortSignal)=>Promise<Inventory>
  logs:(id:string,signal:AbortSignal)=>Promise<Logs>
  action:(id:string,action:Action)=>Promise<{state:string}>
}
const date=(value?:string|null)=>value?new Date(value).toLocaleString('zh-CN',{hour12:false}):'未记录'
const errorText=(error:unknown)=>error instanceof Error?error.message:'请求失败'

export function HostServiceConsole({api}:{api:LocalServiceApi}) {
  const ref=useRef(api);ref.current=api
  const [inventory,setInventory]=useState<Inventory|null>(null)
  const [loading,setLoading]=useState(false)
  const [error,setError]=useState('')
  const [notice,setNotice]=useState('')
  const [busy,setBusy]=useState<string|null>(null)
  const [selected,setSelected]=useState<string|null>(null)
  const [logs,setLogs]=useState<Logs|null>(null)
  const [logError,setLogError]=useState('')
  const [logLoading,setLogLoading]=useState(false)
  const [logRefresh,setLogRefresh]=useState(0)
  const request=useRef<AbortController|null>(null)
  async function refresh(){
    if(request.current)return
    const controller=new AbortController();request.current=controller;setLoading(true)
    try{const value=await ref.current.list(controller.signal);if(!controller.signal.aborted){setInventory(value);setError('')}}
    catch(e){if(!controller.signal.aborted){setInventory(null);setError(errorText(e))}}
    finally{if(request.current===controller){request.current=null;if(!controller.signal.aborted)setLoading(false)}}
  }
  useEffect(()=>{void refresh();const timer=window.setInterval(()=>void refresh(),15000);return()=>{window.clearInterval(timer);request.current?.abort();request.current=null}},[])
  useEffect(()=>{
    if(!selected)return
    const controller=new AbortController();setLogLoading(true);setLogs(null);setLogError('')
    ref.current.logs(selected,controller.signal).then(value=>{if(!controller.signal.aborted)setLogs(value)}).catch(e=>{if(!controller.signal.aborted)setLogError(errorText(e))}).finally(()=>{if(!controller.signal.aborted)setLogLoading(false)})
    return()=>controller.abort()
  },[selected,logRefresh])
  async function execute(row:Service){
    if(!row.action||busy)return
    setBusy(row.service_id);setNotice('');setError('')
    try{await ref.current.action(row.service_id,row.action);setNotice(row.name+'：请求已提交，请通过状态与日志核对执行结果。')}
    catch(e){setError(row.name+'：'+errorText(e))}
    finally{setBusy(null);void refresh();if(selected===row.service_id)setLogRefresh(n=>n+1)}
  }
  return <Flex vertical gap={12}>
    <Card size="small" title="服务清单" extra={<Button onClick={()=>void refresh()} loading={loading}>刷新服务</Button>}>
      {error&&<Alert type="error" showIcon message={error} style={{marginBottom:10}}/>}
      {notice&&<Alert type="info" showIcon message={notice} closable onClose={()=>setNotice('')} style={{marginBottom:10}}/>}
      {inventory&&!inventory.enabled&&<Alert type="warning" showIcon message="当前环境不支持本机服务控制" style={{marginBottom:10}}/>}
      <Table<Service> size="small" rowKey="service_id" dataSource={inventory?.services??[]} loading={loading} pagination={false} scroll={{x:1280}}
        locale={{emptyText:'尚未取得真实服务状态'}}
        columns={[
          {title:'服务名称',width:320,render:(_,r)=><Flex vertical gap={2}><Typography.Text strong>{r.name}</Typography.Text><Typography.Text type="secondary" style={{fontSize:11,overflowWrap:'anywhere'}}>{r.label}</Typography.Text>{r.duty&&<Typography.Text style={{fontSize:12,overflowWrap:'anywhere'}}>{r.duty}</Typography.Text>}</Flex>},
          {title:'运行状态',width:140,render:(_,r)=>{const state=serviceState(r.state);return <Tag color={state.color}>{state.label}</Tag>}},
          {title:'执行 / 退出码',width:125,render:(_,r)=><Flex vertical gap={2}><Typography.Text>次数：{r.runs??'未记录'}</Typography.Text><Typography.Text type={r.last_exit_code!=null&&r.last_exit_code!==0?'danger':'secondary'}>退出码：{r.last_exit_code??'未记录'}</Typography.Text></Flex>},
          {title:'最近日志更新',width:165,render:(_,r)=>date(r.last_log_at)},
          {title:'调度周期',width:105,render:(_,r)=>r.interval_seconds?'每 '+r.interval_seconds+' 秒':'常驻 / 未记录'},
          {title:'异常 / 操作限制',width:210,render:(_,r)=><Flex vertical gap={2}>{r.failure_reason&&<Typography.Text type="danger">{r.failure_reason}</Typography.Text>}{r.action_reason&&<Typography.Text type="secondary">{r.action_reason}</Typography.Text>}{!r.failure_reason&&!r.action_reason&&<Typography.Text type="secondary">—</Typography.Text>}</Flex>},
          {title:'操作',width:160,render:(_,r)=><Space wrap size={4}>{r.action&&<Popconfirm title={'确认'+(r.action==='restart'?'重启':'立即执行')+' '+r.name+'？'} description={r.action==='restart'?'服务可能短暂中断。':'保留原有任务锁、测试及验收门禁。'} onConfirm={()=>execute(r)} okText="确认" cancelText="取消"><Button size="small" type="primary" loading={busy===r.service_id} disabled={busy!==null}>{r.action==='restart'?'重启':'立即执行'}</Button></Popconfirm>}<Button size="small" type="link" onClick={()=>setSelected(r.service_id)}>查看日志</Button></Space>},
        ]}/>
      <Typography.Paragraph type="secondary" style={{margin:'12px 0 0'}}>每15秒刷新。定时服务空闲不代表故障；调度周期不等于精确下次执行时间。最近读取：{date(inventory?.observed_at)}</Typography.Paragraph>
    </Card>
    <Drawer title={(inventory?.services.find(r=>r.service_id===selected)?.name??'服务')+' · 日志与诊断'} open={selected!==null} onClose={()=>setSelected(null)} width="min(460px,100vw)" extra={<Button size="small" loading={logLoading} onClick={()=>setLogRefresh(n=>n+1)}>刷新日志</Button>}>
      {logError&&<Alert type="error" showIcon message={logError}/>}
      {logLoading&&<Typography.Text type="secondary">正在读取日志…</Typography.Text>}
      {logs&&logs.service_id===selected&&<Flex vertical gap={12}>
        <Typography.Text type="secondary">仅展示固定服务日志中的诊断字段及结构化事件；未识别内容不返回。日志可能含历史错误，不等同于当前故障。</Typography.Text>
        {logs.events.length>0&&<Table<Event> size="small" scroll={{x:520}} rowKey={(_,index)=>String(index)} dataSource={logs.events} pagination={{pageSize:10}} columns={[{title:'时间',dataIndex:'at',render:date},{title:'事件',dataIndex:'code'},{title:'SHA',dataIndex:'sha',render:(s:string)=><Typography.Text code title={s}>{s.slice(0,10)}</Typography.Text>},{title:'详情',dataIndex:'detail',render:(s:string)=>s??'—'}]}/>}
        {logs.sources.map(source=><Card key={source.name} size="small" title={source.name} extra={<Typography.Text type="secondary">{date(source.modified_at)}</Typography.Text>}><pre className="hostops-terminal">{source.lines.join('\n')||'无可展示的诊断内容'}</pre><Typography.Text type="secondary">未展示 {source.omitted} 行（非诊断内容或超出条数限制）</Typography.Text></Card>)}
        {!logs.sources.length&&!logs.events.length&&<Empty description="当前服务没有可读取的日志；可能尚未生成或当前用户无权限"/>}
      </Flex>}
    </Drawer>
  </Flex>
}
