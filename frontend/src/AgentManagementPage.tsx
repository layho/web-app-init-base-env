import { useState } from 'react'
import { Alert, Space, Tabs, Typography } from 'antd'
import { AgentPool, AgentProjectStatus } from './AgentPool'
import type { AgentPoolApi, ApplicationAgentApi } from './AgentPool'

type Tab = 'overview' | 'project' | 'resources'

export function AgentManagementPage({capabilityKnown, applicationApi, hostApi}: {
  capabilityKnown: boolean
  applicationApi?: ApplicationAgentApi
  hostApi?: AgentPoolApi
}) {
  const [selected, setSelected] = useState<Tab>('overview')
  // Authorization is derived from the current capability response, never from a URL or a selected tab.
  const active = (selected === 'project' && !applicationApi) || (selected === 'resources' && !hostApi)
    ? 'overview' : selected
  const items = [
    {key:'overview', label:'运行概览'},
    ...(applicationApi ? [{key:'project',label:'本应用任务与调度'}] : []),
    ...(hostApi ? [{key:'resources',label:'全局 Agent 资源池'}] : []),
  ]
  return <Space direction="vertical" size="middle" style={{width:'100%',minWidth:0}}>
    <div className="workspace-page-heading">
      <Typography.Title level={3}>Agent 管理</Typography.Title>
      <Typography.Text type="secondary">任务、会话、执行事件与授权资源 · 根据实际权限显示</Typography.Text>
    </div>
    <Tabs activeKey={active} items={items} onChange={key => {
      if (key === 'overview' || (key === 'project' && applicationApi) || (key === 'resources' && hostApi)) setSelected(key)
    }}/>
    {active === 'overview' && <Space direction="vertical" size="middle" style={{width:'100%'}}>
      {!capabilityKnown ? <Alert type="warning" showIcon message="Agent 权限状态尚未确认" description="系统将自动重试。尚未取得授权前不会请求项目或全局数据。"/> :
        <Alert type="info" showIcon message={applicationApi ? '当前应用已配置 Agent 访问能力' : '当前应用尚无已确认的 Agent 使用权限'}
          description={hostApi ? '当前具备宿主管理能力，使用全局 Agent 资源池管理已授权资源。连接状态以实际请求结果为准。' : '仅展示当前应用获准使用的数据；不会读取宿主全局配置。'}/>}
      {applicationApi && <AgentProjectStatus load={applicationApi.project}/>}
    </Space>}
    {active === 'project' && applicationApi && <AgentPool key="application" api={applicationApi}/>}
    {active === 'resources' && hostApi && <AgentPool key="controller" api={hostApi}/>}
  </Space>
}
