import {useEffect, useRef, useState} from 'react'
import {Alert, Button, Card, Descriptions, Empty, Space, Table, Typography} from 'antd'
import {sessionPage, takeoverView} from './assembly-view.mjs'

type SessionPayload = {available?: boolean; sessions?: unknown}
type HistoryApi = {
  list: (signal: AbortSignal) => Promise<SessionPayload>
  takeover: (execution: number) => Promise<unknown>
}

export function SessionHistory({api}: {api: HistoryApi}) {
  const [payload, setPayload] = useState<SessionPayload | null>(null)
  const [failed, setFailed] = useState(false)
  const [page, setPage] = useState(1)
  const [summary, setSummary] = useState<ReturnType<typeof takeoverView> | null>(null)
  const [summaryFor, setSummaryFor] = useState<number | null>(null)
  const [summaryError, setSummaryError] = useState('')
  const [busy, setBusy] = useState(false)
  const [loadingList, setLoadingList] = useState(true)
  const latest = useRef(api)
  const listGeneration = useRef(0)
  const summaryGeneration = useRef(0)
  latest.current = api
  function load() {
    const generation = ++listGeneration.current
    setLoadingList(true)
    return latest.current.list(new AbortController().signal).then(value => {
      if (generation !== listGeneration.current) return
      setPayload(value)
      setFailed(false)
    }).catch(() => {
      if (generation !== listGeneration.current) return
      setPayload(null)
      setFailed(true)
    }).finally(() => {
      if (generation === listGeneration.current) setLoadingList(false)
    })
  }
  useEffect(() => {
    void load()
    return () => { listGeneration.current += 1; summaryGeneration.current += 1 }
  }, [])
  const view = payload ? sessionPage(payload, page) : null
  async function openSummary(execution: number) {
    const generation = ++summaryGeneration.current
    setBusy(true)
    setSummary(null)
    setSummaryFor(execution)
    setSummaryError('')
    try {
      const body = takeoverView(await latest.current.takeover(execution))
      if (generation !== summaryGeneration.current) return
      setSummary(body)
    } catch (error) {
      if (generation !== summaryGeneration.current) return
      setSummary(null)
      setSummaryError(error instanceof Error ? error.message : '接管摘要读取失败')
    } finally {
      if (generation === summaryGeneration.current) setBusy(false)
    }
  }
  const fieldLabel: Record<string, string> = {
    task: '任务', state: '状态', checkpoint: '检查点', summary: '摘要', head: '提交', cursor: '首页游标',
  }
  return <Card title="会话历史" extra={<Button size="small" disabled={loadingList} onClick={() => void load()}>刷新</Button>}>
    {failed && <Alert type="warning" showIcon message="会话历史读取失败" description="不会把失败显示成空列表。"/>}
    {!failed && !view && <Alert type="info" showIcon message="正在读取会话历史"/>}
    {view?.state === 'unavailable' && <Alert type="info" showIcon message="当前实例未接入 Agent 会话服务"/>}
    {view?.state === 'unknown' && <Alert type="warning" showIcon message="会话记录格式未知"/>}
    {view?.state === 'empty' && <Empty description="当前应用暂无会话记录" image={Empty.PRESENTED_IMAGE_SIMPLE}/>}
    {view?.state === 'ready' && <Space direction="vertical" style={{width: '100%'}}>
      <Table size="small" pagination={false} rowKey={row => String(row.execution ?? row.task)} dataSource={view.rows} columns={[
        {title: '执行', dataIndex: 'execution', width: 80, render: (value: number | null) => value ?? '未知'},
        {title: '任务', dataIndex: 'task', ellipsis: true, render: (value: string) => value || '未记录'},
        {title: '状态', dataIndex: 'state', width: 110, render: (value: string) => value || '未知'},
        {title: '结果', dataIndex: 'outcome', width: 110, render: (value: string) => value || '未结束'},
        {title: '检查点', width: 90, render: (_, row) => row.checkpoints === null ? '未知' : String(row.checkpoints)},
        {title: '操作', width: 140, render: (_, row) => row.execution
          ? <Button size="small" loading={busy} onClick={() => void openSummary(row.execution!)}>查看接管摘要</Button>
          : <Typography.Text type="secondary">缺少执行编号</Typography.Text>},
      ]}/>
      <Space>
        <Button size="small" disabled={view.page <= 1} onClick={() => setPage(view.page - 1)}>上一页</Button>
        <Typography.Text type="secondary">第 {view.page} / {view.pages} 页</Typography.Text>
        <Button size="small" disabled={view.page >= view.pages} onClick={() => setPage(view.page + 1)}>下一页</Button>
      </Space>
    </Space>}
    {summaryError && <Alert style={{marginTop: 12}} type="error" showIcon message={summaryError}/>}
    {summary?.state === 'unknown' && <Alert style={{marginTop: 12}} type="warning" showIcon message="接管摘要格式未知"/>}
    {summary?.state === 'ready' && <Descriptions style={{marginTop: 12}} size="small" column={1} title={`执行 ${summaryFor ?? '未知'} 的接管摘要`} items={[
      ...summary.fields.map(field => ({key: field.key, label: fieldLabel[field.key] ?? field.key, children: field.value || '未记录'})),
      {key: 'checkpoints', label: '最近检查点', children: summary.checkpoints.length
        ? summary.checkpoints.map((row, index) => <div key={index}>
          {/^\d+$/.test(row.at) ? `${new Date(Number(row.at) * 1000).toLocaleString('zh-CN', {hour12: false})} · ` : ''}
          {(row.stage || '未知阶段')} · {(row.summary || '无摘要')}
          {row.head ? ` · ${row.head}` : ''}
          {row.workspace ? ` · 工作区 ${row.workspace}` : ''}
          {row.next_action ? ` · 下一步 ${row.next_action}` : ''}
          {row.external_wait ? ` · 等待 ${row.external_wait}` : ''}
          {row.side_effects ? ` · 副作用 ${row.side_effects}` : ''}
          {row.acceptance ? ` · 验收 ${row.acceptance}` : ''}
        </div>)
        : '无'},
      {key: 'messages', label: '公开消息首页', children: summary.messages.length
        ? summary.messages.map((row, index) => <div key={index}>
          {row.role} · {row.kind} · {row.summary || '无摘要'}
          {[row.eventId, row.head, row.pull, row.receipt].filter(Boolean).join(' · ')
            ? ` · ${[row.eventId, row.head, row.pull, row.receipt].filter(Boolean).join(' · ')}` : ''}
        </div>)
        : '无'},
    ]}/>}
    <Typography.Paragraph type="secondary" style={{marginTop: 12, marginBottom: 0}}>查看接管摘要只读取本项目的公开字段，不转移执行所有权。检查点是最近五条。消息是按序号从早到晚的第一页，最多八条。首页游标是这一页的最后序号；只有没有更晚的消息时，它才等于该执行的最新序号。</Typography.Paragraph>
  </Card>
}
