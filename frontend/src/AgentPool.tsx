import { useEffect, useRef, useState } from 'react'
import { Alert, Button, Card, Form, Input, InputNumber, Select, Space, Switch, Table, Tag, Typography } from 'antd'

type Environment = 'preview' | 'main' | 'standalone'
type Account = { id: string; concurrency: number }
type Agent = { id: string; vendor: string; account: string; model: string | null; effort: string | null; enabled: number }
type Application = { project: string; repository: string; environment: Environment; enrolled: number }
type Grant = { project: string; environment: Environment; agent: string }
type Source = { id: string; kind: string; location: string; scope: string; project?: string; environment?: Environment }
type Pool = { concurrency: number; accounts: Account[]; agents: Agent[]; applications: Application[];
  grants: Grant[]; sources: Source[]; cooldowns: { account: string; until_epoch: number }[] }
type Execution = { id: number; task: string; state: string; agent: string | null; session: string | null; reason: string | null }
type Project = { project: string; repository: string; environment: Environment; sources: Source[]; executions: Execution[];
  delivery: {merge: string; state: string} | null;
  logs: {sequence: number; execution: number; stage: string; timestamp: number}[] }
type ProjectAction = {action: 'accept' | 'run' | 'instruction' | 'control'; values: Record<string, unknown>}
type Change = { action: 'resources' | 'application' | 'authorization' | 'source'; values: Record<string, unknown> }
export type AgentPoolApi = {
  pool: (signal: AbortSignal) => Promise<Pool>
  save: (change: Change) => Promise<Pool>
}
export type ApplicationAgentApi = {
  project: (signal: AbortSignal) => Promise<Project>
  act: (change: ProjectAction) => Promise<unknown>
}
const environments = ['preview', 'main', 'standalone'].map(value => ({value}))
const commandLabels: Record<string, string> = {
  capacity: '宿主并发', account: '账户额度', agent: '执行实例',
  application: '登记应用', authorization: '应用授权', source: '任务来源',
}
const states: Record<string, string> = {
  pending: '待领取', leased: '执行中', completed: '已完成执行', failed: '执行失败', stopped: '已停止',
}
const reasons: Record<string, string> = {
  claimed: '执行已领取', session_opened: '会话已开启', local_checks_passed: '本地检查通过',
  completed: '执行结束', failed: '执行失败', instruction_queued: '网页指令已排队',
  operator_paused: '已请求暂停', operator_cancelled: '已请求取消', resumed: '已恢复排队', stopped: '已停止',
  provider_quota: '账户额度耗尽', executor_interrupted: '执行进程中断', local_regression: '联合回归未通过',
}

export function AgentPool({api}: {api: AgentPoolApi | ApplicationAgentApi}) {
  const latest = useRef(api)
  latest.current = api
  const [pool, setPool] = useState<Pool | null>(null)
  const [project, setProject] = useState<Project | null>(null)
  const [command, setCommand] = useState('capacity')
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const [acting, setActing] = useState(false)
  const [projectMessage, setProjectMessage] = useState('')
  const [instructionJob, setInstructionJob] = useState<Execution | null>(null)
  const [instruction, setInstruction] = useState('')
  const [instructionId, setInstructionId] = useState('')
  const [loaded, setLoaded] = useState(false)
  const [form] = Form.useForm<Record<string, unknown>>()
  useEffect(() => {
    const stop = new AbortController()
    const refresh = () => {
      const current = latest.current
      const pending = 'pool' in current
        ? current.pool(stop.signal).then(data => { if (!stop.signal.aborted) setPool(data) })
        : current.project(stop.signal).then(data => { if (!stop.signal.aborted) setProject(data) })
      void pending.catch(() => {
        if (!stop.signal.aborted) { setPool(null); setProject(null) }
      }).finally(() => { if (!stop.signal.aborted) setLoaded(true) })
    }
    refresh()
    const interval = window.setInterval(refresh, 5000)
    return () => { stop.abort(); window.clearInterval(interval) }
  }, [])

  async function save(values: Record<string, unknown>) {
    const current = latest.current
    if (!('save' in current)) return
    let change: Change
    if (command === 'agent') {
      change = {action: 'resources', values: {...values, model: values.model || null, effort: values.effort || null,
        enabled: values.enabled ?? true}}
    } else if (command === 'authorization') {
      change = {action: command, values: {...values, enabled: values.enabled ?? true}}
    } else if (command === 'capacity' || command === 'account') {
      change = {action: 'resources', values}
    } else {
      change = {action: command === 'source' ? 'source' : 'application', values}
    }
    setError('')
    setSaving(true)
    try {
      setPool(await current.save(change))
    } catch {
      setError('Agent 配置未保存。请核对登记信息、权限和服务连接。')
    } finally {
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

  const field = (name: string, label: string) =>
    <Form.Item name={name} label={label} rules={[{required: true}]}><Input /></Form.Item>
  const scope = <>
    {field('project', '应用标识')}
    <Form.Item name="environment" label="环境" rules={[{required: true}]}><Select options={environments} /></Form.Item>
  </>
  return <Space direction="vertical" size="middle" style={{width: '100%'}}>
    {!pool && !project && loaded && <Alert type="info" message="当前实例尚未连接已授权的 Agent 服务" />}
    {pool && <Card title="Agent 资源池">
      <Space wrap>
        <Tag>宿主并发 {pool.concurrency}</Tag>
        {pool.accounts.map(account => <Tag key={account.id}>{account.id} · 并发 {account.concurrency}</Tag>)}
        {pool.cooldowns.map(account => <Tag color="warning" key={account.account}>{account.account} · 恢复于 {
          new Date(account.until_epoch * 1000).toLocaleTimeString()}</Tag>)}
      </Space>
      <Table<Agent> size="small" rowKey="id" dataSource={pool.agents} pagination={false} columns={[
        {title: '实例', dataIndex: 'id'}, {title: '提供方', dataIndex: 'vendor'}, {title: '账户', dataIndex: 'account'},
        {title: '模型', dataIndex: 'model', render: value => value || '默认'},
        {title: '状态', dataIndex: 'enabled', render: enabled => enabled ? '启用' : '停用'},
      ]} />
      <Table<Application> size="small" rowKey={row => row.project + '/' + row.environment}
        dataSource={pool.applications} pagination={false} columns={[
          {title: '应用', dataIndex: 'project'}, {title: '仓库', dataIndex: 'repository'}, {title: '环境', dataIndex: 'environment'},
          {title: '登记', dataIndex: 'enrolled', render: enrolled => enrolled ? '已登记' : '待登记'},
          {title: '授权实例', render: (_, row) => pool.grants.filter(grant => grant.project === row.project &&
            grant.environment === row.environment).map(grant => grant.agent).join('、') || '—'},
        ]} />
      <Select aria-label="配置操作" value={command} style={{minWidth: 160}} options={Object.entries(commandLabels).map(
        ([value, label]) => ({value, label}))} onChange={value => {setCommand(value); form.resetFields()}} />
      <Form key={command} form={form} layout="vertical" onFinish={save} preserve={false} initialValues={{enabled: true}}>
        {command === 'account' && field('account', '账户标识')}
        {(command === 'capacity' || command === 'account') && <Form.Item name="concurrency" label="最大并发"
          rules={[{required: true}]}><InputNumber min={1} max={256} /></Form.Item>}
        {command === 'agent' && <>
          {field('agent', '实例标识')}{field('vendor', '提供方')}
          <Form.Item name="account" label="共享账户" rules={[{required: true}]}>
            <Select options={pool.accounts.map(account => ({value: account.id}))} />
          </Form.Item>
          <Form.Item name="model" label="模型"><Input placeholder="默认" /></Form.Item>
          <Form.Item name="effort" label="推理强度"><Select allowClear options={['low','medium','high','xhigh'].map(value => ({value}))} /></Form.Item>
        </>}
        {(command === 'source' || command === 'authorization' || command === 'application') && scope}
        {command === 'application' && field('repository', 'GitHub 仓库')}
        {command === 'authorization' && <Form.Item name="agent" label="实例" rules={[{required: true}]}>
          <Select options={pool.agents.map(agent => ({value: agent.id}))} />
        </Form.Item>}
        {command === 'source' && <>
          {field('source', '来源标识')}
          <Form.Item name="kind" label="来源类型" rules={[{required: true}]}>
            <Select options={['github','feedback','custom'].map(value => ({value}))} />
          </Form.Item>
          {field('location', '仓库或地址')}{field('scope', '领取标签或来源范围')}
        </>}
        {(command === 'agent' || command === 'authorization') &&
          <Form.Item name="enabled" label={command === 'agent' ? '启用实例' : '授予权限'} valuePropName="checked"><Switch /></Form.Item>}
        {error && <Alert type="error" message={error} />}
        <Button htmlType="submit" type="primary" loading={saving}>保存配置</Button>
      </Form>
    </Card>}
    {project && <Card title={project.project + ' · ' + project.environment}>
      <Typography.Paragraph>{project.repository}</Typography.Paragraph>
      {project.delivery && <Space wrap>
        <Typography.Text code>{project.delivery.merge}</Typography.Text>
        {project.delivery.state === 'preview' && <Button type="primary" loading={acting}
          onClick={() => void act({action: 'accept', values: {merge: project.delivery?.merge}})}>验收并发布 Main</Button>}
        {project.delivery.state === 'accepted' && <Tag color="processing">正在发布 Main</Tag>}
        {project.delivery.state === 'complete' && <Tag color="success">已发布并复核</Tag>}
      </Space>}
      {projectMessage && <Typography.Paragraph role="status">{projectMessage}</Typography.Paragraph>}
      <Space wrap>{project.sources.map(source => <Tag key={source.id}>{source.id} · {source.scope}</Tag>)}</Space>
      <Table<Execution> size="small" rowKey="id" dataSource={project.executions} columns={[
        {title: '任务', dataIndex: 'task'}, {title: '状态', dataIndex: 'state', render: value => states[value] || value},
        {title: '实例', dataIndex: 'agent'}, {title: '会话', dataIndex: 'session'},
        {title: '诊断', dataIndex: 'reason', render: value => reasons[value] || '—'},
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
    </Card>}
  </Space>
}
