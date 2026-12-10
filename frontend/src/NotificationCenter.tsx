import { useEffect, useRef, useState } from 'react'
import type { Key } from 'react'
import {
  Alert, Button, Card, Col, Descriptions, Drawer, Empty, Flex, Form, Input, InputNumber,
  Modal, Popconfirm, Row, Select, Space, Switch, Table, Tabs, Tag, Typography, message,
} from 'antd'
import { ReloadOutlined, SendOutlined } from '@ant-design/icons'

type Api = <T>(path: string, init?: RequestInit, csrf?: string) => Promise<T>

export type NotificationCenterProps = {
  api: Api
  csrf: string | undefined
  onNavigate: (page: string) => void
  onUnreadChange?: (unread: number) => void
}

type MessageRow = {
  sequence: number; event: string; severity: string; title: string; body: string
  created: number; read: boolean; archived: boolean; cleared: boolean
  task?: string | null; candidate?: number | null; transition?: string | null
  task_title?: string | null; link?: { kind: string; label: string; path: string } | null
}
type DetailPayload = MessageRow & { deliveries?: DeliveryRow[] }
type SubscriptionRow = {
  event: string; enabled: boolean; quiet_start: number; quiet_end: number
  digest: boolean; digest_hour: number; channels: string[]; recipients: string[]
  severity: string; source: 'app' | 'global' | 'default'
}
type ChannelRow = {
  id: number | null; channel: string; name: string; config: Record<string, unknown>
  enabled: boolean; verified: string; builtin: boolean
}
type DeliveryRow = {
  sequence: number; message: number; event: string; title: string; task?: string | null
  candidate?: number | null; created: number; channel: string; state: string
  attempts: number; next_attempt: number; delivered_at?: number | null
  unknown_at?: number | null; last_attempt: number; last_error?: string | null
  idempotency?: string | null; channel_name: string; recipients: string[]
  project?: string | null; environment?: string | null
}
type Settings = {
  available?: boolean; default_recipients: string[]; recipient_groups: string[]
  timezone: string; quiet_start: number; quiet_end: number; weekday_enabled: boolean
  weekend_enabled: boolean; severity_normal: boolean; severity_important: boolean
  severity_urgent: boolean; urgent_break_quiet: boolean
}
type Stats = {
  available?: boolean; today: number; delivered: number; abnormal: number; unread: number
  reason?: string
}

const EVENTS: Record<string, string> = {
  task_claimed: '任务领取', development_complete: '开发完成', pr_ready: 'PR 就绪',
  macci_passed: '正式测试通过', macci_failed: '正式测试失败', daily_digest: '每日摘要',
  preview_deployed: 'Preview 部署', awaiting_acceptance: '等待验收',
  acceptance_rejected: '验收拒绝', main_published: 'Main 发布', task_completed: '任务完成',
  quota_exhausted: '额度耗尽', quota_recovered: '额度恢复', agent_takeover: 'Agent 接管',
  service_anomaly: '服务异常', service_recovered: '服务恢复', receipt_failed: '回执失败',
  stalled_no_progress: '长期无进展',
}
const SEVERITY: Record<string, string> = {
  info: '普通', success: '成功', warning: '重要', error: '紧急',
}
const CHANNELS: { value: string; label: string }[] = [
  { value: 'inapp', label: '站内通知' }, { value: 'smtp', label: 'SMTP 邮件' },
  { value: 'wecom', label: '企业微信机器人' }, { value: 'webhook', label: '自定义 Webhook' },
]
const SOURCE_LABEL: Record<string, string> = { app: '应用规则', global: '全局默认', default: '内置默认' }
const STATE_LABEL: Record<string, { label: string; color: string }> = {
  pending: { label: '待投递', color: 'default' }, claimed: { label: '投递中', color: 'processing' },
  delivered: { label: '已送达', color: 'success' }, retry: { label: '等待重试', color: 'warning' },
  unknown: { label: '结果未知', color: 'orange' }, failed: { label: '失败', color: 'error' },
  cancelled: { label: '已取消', color: 'default' },
}
const TIMEZONES = ['Asia/Shanghai', 'Asia/Hong_Kong', 'Asia/Tokyo', 'Asia/Singapore',
  'Europe/London', 'America/New_York', 'America/Los_Angeles', 'UTC']

function minutesToTime(minutes: number | null | undefined) {
  const value = Number.isInteger(minutes) ? minutes as number : 0
  const hour = Math.floor(((value % 1440) + 1440) % 1440 / 60)
  const minute = ((value % 1440) + 1440) % 1440 % 60
  return `${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}`
}
function timeToMinutes(value: string | null | undefined) {
  const match = /^(\d{1,2}):(\d{2})$/.exec(value ?? '')
  if (!match) return 0
  return (Number(match[1]) % 24) * 60 + Number(match[2])
}
function afterFor(time?: string) {
  const now = Date.now()
  if (time === 'today') {
    const start = new Date()
    start.setHours(0, 0, 0, 0)
    return Math.floor(start.getTime() / 1000)
  }
  if (time === '7d') return Math.floor(now / 1000) - 7 * 86400
  if (time === '30d') return Math.floor(now / 1000) - 30 * 86400
  return undefined
}
function formatTime(epoch: number | null | undefined) {
  return epoch ? new Date(epoch * 1000).toLocaleString('zh-CN', { hour12: false }) : '—'
}
function splitRecipients(value: string | undefined) {
  return (value ?? '').split(/[,;\n]/).map(item => item.trim()).filter(Boolean)
}
function joinRecipients(value: string[] | undefined) {
  return (value ?? []).join('\n')
}

function QuietRange({ value, onChange, disabled }: {
  value?: { start: number; end: number }; onChange?: (v: { start: number; end: number }) => void
  disabled?: boolean
}) {
  const options = Array.from({ length: 48 }, (_, index) => {
    const hour = Math.floor(index / 2); const minute = index % 2 ? 30 : 0
    return { value: index * 30, label: `${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}` }
  })
  return <Space wrap>
    <Select size="small" style={{ width: 108 }} disabled={disabled}
      value={value?.start ?? 0} options={options}
      onChange={start => onChange?.({ start, end: value?.end ?? 0 })} />
    <Typography.Text type="secondary">至</Typography.Text>
    <Select size="small" style={{ width: 108 }} disabled={disabled}
      value={value?.end ?? 0} options={options}
      onChange={end => onChange?.({ start: value?.start ?? 0, end })} />
  </Space>
}

function SeverityTag({ severity }: { severity: string }) {
  const color = severity === 'error' ? 'error' : severity === 'warning' ? 'warning'
    : severity === 'success' ? 'success' : 'default'
  return <Tag color={color}>{SEVERITY[severity] ?? severity}</Tag>
}

function ChannelTags({ channels }: { channels: string[] }) {
  return <Space size={4} wrap>{channels.map(channel => <Tag key={channel} color={channel === 'inapp' ? 'blue' : undefined}>{CHANNELS.find(item => item.value === channel)?.label ?? channel}</Tag>)}</Space>
}

export function NotificationCenter({ api, csrf, onNavigate, onUnreadChange }: NotificationCenterProps) {
  const [activeTab, setActiveTab] = useState('messages')
  const [messages, setMessages] = useState<MessageRow[]>([])
  const [loadingMessages, setLoadingMessages] = useState(false)
  const [hasMore, setHasMore] = useState(false)
  const [selectedRows, setSelectedRows] = useState<Key[]>([])
  const [detail, setDetail] = useState<DetailPayload | null>(null)
  const [stats, setStats] = useState<Stats>({ today: 0, delivered: 0, abnormal: 0, unread: 0 })
  const [filters, setFilters] = useState<{ event?: string; severity?: string; read?: 'all' | 'unread' | 'read'; archived?: 'all' | 'yes' | 'no'; time?: 'all' | 'today' | '7d' | '30d' }>({ read: 'all', archived: 'all', time: 'all' })
  const [subscriptions, setSubscriptions] = useState<SubscriptionRow[]>([])
  const [channels, setChannels] = useState<ChannelRow[]>([])
  const [deliveries, setDeliveries] = useState<DeliveryRow[]>([])
  const [deliveryFilters, setDeliveryFilters] = useState<{ channel?: string; state?: string; event?: string; time?: 'all' | 'today' | '7d' | '30d' }>({ time: 'all' })
  const [settings, setSettings] = useState<Settings | null>(null)
  const [loading, setLoading] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [channelModal, setChannelModal] = useState<{ open: boolean; editing?: ChannelRow }>({ open: false })
  const [subscriptionModal, setSubscriptionModal] = useState<SubscriptionRow | null>(null)
  const [batchModal, setBatchModal] = useState(false)
  const [references, setReferences] = useState<{ subscriptions: string[]; pending: number } | null>(null)
  const [pendingDeleteChannel, setPendingDeleteChannel] = useState<ChannelRow | null>(null)
  const [deliveryDetail, setDeliveryDetail] = useState<DeliveryRow | null>(null)
  const [settingsForm] = Form.useForm()
  const [channelForm] = Form.useForm()
  const [subscriptionForm] = Form.useForm()
  const [batchForm] = Form.useForm()
  const mounted = useRef(true)
  useEffect(() => { mounted.current = true; return () => { mounted.current = false } }, [])

  async function runAction(task: () => Promise<unknown>) {
    try { await task() } catch { /* call() already surfaces the message */ }
  }
  async function call<T>(path: string, init: RequestInit = {}) {
    setNotice(null)
    try {
      return await api<T>(path, init, csrf)
    } catch (error) {
      setNotice(error instanceof Error ? error.message : '请求失败')
      throw error
    }
  }

  async function openDetail(sequence: number) {
    try {
      const value = await api<DetailPayload>(`/api/notifications/detail?sequence=${sequence}`, { method: 'POST' }, csrf)
      if (mounted.current) setDetail(value)
    } catch (error) {
      setNotice(error instanceof Error ? error.message : '通知详情读取失败')
    }
  }
  async function loadStats() {
    try {
      const value = await api<Stats>('/api/notifications/stats')
      if (!mounted.current) return
      setStats(value)
      if (Number.isFinite(value.unread)) onUnreadChange?.(value.unread)
    } catch { /* badge polling is best-effort */ }
  }
  async function loadMessages(reset = false) {
    setLoadingMessages(true)
    try {
      const before = !reset && messages.length ? messages[messages.length - 1].sequence : undefined
      const payload: Record<string, unknown> = { limit: 50 }
      if (before !== undefined) payload.before = before
      const after = afterFor(filters.time)
      if (after !== undefined) payload.created_after = after
      if (filters.event) payload.event = filters.event
      if (filters.severity) payload.severity = filters.severity
      if (filters.read !== 'all') payload.read = filters.read === 'unread' ? false : true
      if (filters.archived !== 'all') payload.archived = filters.archived === 'yes'
      const rows = await call<MessageRow[]>('/api/notifications/query', {
        method: 'POST', body: JSON.stringify(payload),
      })
      if (!mounted.current) return
      setMessages(current => reset ? rows : [...current, ...rows.filter(row => !current.some(item => item.sequence === row.sequence))])
      setHasMore(rows.length === 50)
    } catch (error) { setNotice(error instanceof Error ? error.message : '消息加载失败') } finally { if (mounted.current) setLoadingMessages(false) }
  }
  async function loadSubscriptions() {
    setLoading('subscriptions')
    try {
      const payload = await api<{ available: boolean; subscriptions: SubscriptionRow[]; reason?: string }>('/api/notifications/subscriptions')
      if (!mounted.current) return
      setSubscriptions(payload.available ? payload.subscriptions : [])
      if (!payload.available) setNotice(payload.reason ? `订阅规则不可用：${payload.reason}` : '订阅规则不可用')
    } catch (error) { setNotice(error instanceof Error ? error.message : '订阅规则加载失败') } finally { if (mounted.current) setLoading(null) }
  }
  async function loadChannels() {
    setLoading('channels')
    try {
      const payload = await api<{ available: boolean; channels: ChannelRow[] }>('/api/notifications/channels/list')
      if (!mounted.current) return
      setChannels(payload.available ? payload.channels : [])
      if (!payload.available) setNotice('通知渠道暂不可用：未配置 Agent 服务权限或服务不可用')
    } catch (error) { setNotice(error instanceof Error ? error.message : '渠道加载失败') } finally { if (mounted.current) setLoading(null) }
  }
  async function loadDeliveries() {
    setLoading('deliveries')
    try {
      const payload: Record<string, unknown> = { limit: 100 }
      if (deliveryFilters.channel) payload.channel = deliveryFilters.channel
      if (deliveryFilters.state) payload.state = deliveryFilters.state
      if (deliveryFilters.event) payload.event = deliveryFilters.event
      const after = afterFor(deliveryFilters.time)
      if (after !== undefined) payload.after = after
      const value = await call<{ available: boolean; deliveries: DeliveryRow[] }>('/api/notifications/deliveries', {
        method: 'POST', body: JSON.stringify(payload),
      })
      if (!mounted.current) return
      setDeliveries(value.available ? value.deliveries : [])
      if (!value.available) setNotice('投递记录暂不可用：未配置 Agent 服务权限或服务不可用')
    } catch (error) { setNotice(error instanceof Error ? error.message : '投递记录加载失败') } finally { if (mounted.current) setLoading(null) }
  }
  async function loadSettings() {
    setLoading('settings')
    try {
      const value = await api<Settings>('/api/notifications/settings')
      if (mounted.current) setSettings(value)
    } catch (error) { setNotice(error instanceof Error ? error.message : '通知设置加载失败') } finally { if (mounted.current) setLoading(null) }
  }

  useEffect(() => {
    void loadStats()
    const timer = window.setInterval(() => void loadStats(), 30000)
    return () => window.clearInterval(timer)
  }, [])

  useEffect(() => {
    if (activeTab === 'messages') void loadMessages(true)
    if (activeTab === 'subscriptions') void loadSubscriptions()
    if (activeTab === 'channels') void loadChannels()
    if (activeTab === 'deliveries') void loadDeliveries()
    if (activeTab === 'settings') void loadSettings()
  }, [activeTab])

  useEffect(() => {
    if (activeTab === 'messages') void loadMessages(true)
  }, [filters])

  useEffect(() => {
    if (activeTab === 'deliveries') void loadDeliveries()
  }, [deliveryFilters])

  async function refreshActive() {
    if (activeTab === 'messages') { void loadStats(); void loadMessages(true) }
    if (activeTab === 'subscriptions') void loadSubscriptions()
    if (activeTab === 'channels') void loadChannels()
    if (activeTab === 'deliveries') void loadDeliveries()
    if (activeTab === 'settings') void loadSettings()
  }

  async function markRead(sequence: number) {
    await call(`/api/notifications/read?sequence=${sequence}`, { method: 'POST' })
    setMessages(current => current.map(row => row.sequence === sequence ? { ...row, read: true } : row))
    void loadStats()
  }
  async function markAllRead() {
    await call('/api/notifications/read-all', { method: 'POST' })
    setMessages(current => current.map(row => ({ ...row, read: true })))
    void loadStats()
  }
  async function bulk(action: 'archive' | 'clear') {
    const sequences = selectedRows.map(Number)
    if (!sequences.length) { message.warning('请先选择消息'); return }
    await call(`/api/notifications/${action}`, { method: 'POST', body: JSON.stringify({ sequences, all: false }) })
    setSelectedRows([])
    void loadMessages(true)
    void loadStats()
  }
  async function bulkClear() {
    const sequences = selectedRows.map(Number)
    if (!sequences.length) { message.warning('请先选择消息'); return }
    await call('/api/notifications/clear', { method: 'POST', body: JSON.stringify({ sequences, all: false }) })
    setSelectedRows([])
    void loadMessages(true)
    void loadStats()
  }

  async function saveSubscription(row: SubscriptionRow) {
    await call('/api/notifications/subscriptions/rule', {
      method: 'PUT', body: JSON.stringify({
        event: row.event, enabled: row.enabled, quiet_start: row.quiet_start,
        quiet_end: row.quiet_end, digest: row.digest, digest_hour: row.digest_hour,
        channels: row.channels, recipients: row.recipients,
      }),
    })
    message.success('订阅规则已保存')
    setSubscriptionModal(null)
    void loadSubscriptions()
  }
  async function deleteSubscription(event: string) {
    await call(`/api/notifications/subscriptions/delete?event=${encodeURIComponent(event)}`, { method: 'POST' })
    message.success('已删除应用规则，回落到全局或内置默认')
    void loadSubscriptions()
  }
  async function resetSubscriptions() {
    await call('/api/notifications/subscriptions/reset', { method: 'POST' })
    message.success('已恢复默认订阅规则')
    void loadSubscriptions()
  }
  async function saveBatch(values: Record<string, unknown>) {
    const events = (values.events as string[]) ?? []
    if (!events.length) { message.warning('请选择至少一个事件'); return }
    const channels = (values.channels as string[]) ?? ['inapp']
    const recipients = splitRecipients(values.recipients as string)
    for (const event of events) {
      await call('/api/notifications/subscriptions/rule', {
        method: 'PUT', body: JSON.stringify({
          event, enabled: values.enabled !== false,
          quiet_start: values.quiet_start ?? 0, quiet_end: values.quiet_end ?? 0,
          digest: values.digest ?? false, digest_hour: values.digest_hour ?? 9,
          channels, recipients,
        }),
      })
    }
    message.success('已批量配置订阅规则')
    setBatchModal(false)
    void loadSubscriptions()
  }

  async function saveChannel(values: Record<string, unknown>) {
    const config: Record<string, unknown> = {}
    if (values.channel === 'smtp') {
      config.host = values.host; config.port = values.port
      if (values.username) config.username = values.username
      if (values.from) config.from = values.from
      const recipients = splitRecipients(values.recipients as string)
      if (recipients.length) config.recipients = recipients
    } else if (values.channel === 'wecom') {
      const recipients = splitRecipients(values.recipients as string)
      if (recipients.length) config.recipients = recipients
    } else if (values.channel === 'webhook') {
      if (values.url) config.url = values.url
    }
    await call('/api/notifications/channels/instance', {
      method: 'PUT', body: JSON.stringify({
        channel: values.channel, name: values.name, enabled: values.enabled !== false,
        config, instance_id: channelModal.editing?.id ?? null,
      }),
    })
    message.success('渠道实例已保存')
    setChannelModal({ open: false })
    void loadChannels()
  }
  async function testChannel(channel: ChannelRow) {
    await call('/api/notifications/channels/test-instance?channel=' + encodeURIComponent(channel.channel)
      + (channel.id != null ? `&instance_id=${channel.id}` : ''), { method: 'POST' })
    message.success('测试发送已提交')
    void loadChannels()
  }
  async function inspectReferences(channel: ChannelRow) {
    const value = await call<{ exists: boolean; subscriptions: string[]; pending: number }>(
      `/api/notifications/channels/references?instance_id=${channel.id}`, { method: 'POST' })
    setReferences(value)
    setPendingDeleteChannel(channel)
  }
  async function deleteChannel(channel: ChannelRow) {
    await call(`/api/notifications/channels/delete?instance_id=${channel.id}`, { method: 'POST' })
    message.success('渠道实例已删除')
    setReferences(null)
    setPendingDeleteChannel(null)
    void loadChannels()
  }
  async function retryDelivery(row: DeliveryRow) {
    await call(`/api/notifications/deliveries/retry?sequence=${row.sequence}`, { method: 'POST' })
    message.success('已重新入队')
    void loadDeliveries()
  }
  async function saveSettings(values: Settings) {
    await call('/api/notifications/settings', { method: 'PUT', body: JSON.stringify(values) })
    message.success('通知设置已保存')
    void loadSettings()
  }

  const messageColumns = [
    { title: '', dataIndex: 'sequence', width: 40, render: (_: unknown, row: MessageRow) => row.read ? null : <Tag color="blue">未读</Tag> },
    { title: '标题', dataIndex: 'title', render: (value: string, row: MessageRow) => <Space direction="vertical" size={0}><Typography.Text strong={!row.read}>{value}</Typography.Text><Typography.Text type="secondary" style={{ fontSize: 12 }}>{EVENTS[row.event] ?? row.event}</Typography.Text></Space> },
    { title: '重要程度', dataIndex: 'severity', width: 96, render: (value: string) => <SeverityTag severity={value} /> },
    { title: '时间', dataIndex: 'created', width: 170, render: formatTime },
    { title: '操作', key: 'actions', width: 150, render: (_: unknown, row: MessageRow) => <Space size={4} wrap>
      {!row.read && <Button size="small" type="link" onClick={() => void runAction(() => markRead(row.sequence))}>标记已读</Button>}
      <Button size="small" type="link" onClick={() => void openDetail(row.sequence)}>详情</Button>
    </Space> },
  ]
  const deliveryColumns = [
    { title: '通知', dataIndex: 'title', render: (value: string, row: DeliveryRow) => <Space direction="vertical" size={0}><Typography.Text>{value}</Typography.Text><Typography.Text type="secondary" style={{ fontSize: 12 }}>{EVENTS[row.event] ?? row.event}</Typography.Text></Space> },
    { title: '渠道', dataIndex: 'channel', width: 120, render: (value: string) => CHANNELS.find(item => item.value === value)?.label ?? value },
    { title: '收件人', dataIndex: 'recipients', width: 180, render: (value: string[]) => (value ?? []).join('、') || '—' },
    { title: '状态', dataIndex: 'state', width: 100, render: (value: string) => <Tag color={STATE_LABEL[value]?.color}>{STATE_LABEL[value]?.label ?? value}</Tag> },
    { title: '尝试', dataIndex: 'attempts', width: 70 },
    { title: '最后尝试', dataIndex: 'last_attempt', width: 170, render: formatTime },
    { title: '下次重试', dataIndex: 'next_attempt', width: 170, render: (value: number) => value ? formatTime(value) : '—' },
    { title: '操作', key: 'actions', width: 130, render: (_: unknown, row: DeliveryRow) => <Space size={4} wrap>
      <Button size="small" type="link" onClick={() => setDeliveryDetail(row)}>诊断</Button>
      {['failed', 'unknown', 'retry', 'cancelled'].includes(row.state) && <Button size="small" type="link" onClick={() => void runAction(() => retryDelivery(row))}>重试</Button>}
    </Space> },
  ]

  function openNewChannel() {
    setChannelModal({ open: true, editing: undefined })
    channelForm.resetFields()
    channelForm.setFieldsValue({ channel: 'smtp', enabled: true, port: 587, name: '' })
  }
  function openEditChannel(row: ChannelRow) {
    setChannelModal({ open: true, editing: row })
    const editable: Record<string, unknown> = { channel: row.channel, name: row.name, enabled: row.enabled }
    if (row.channel === 'smtp') {
      editable.host = row.config.host
      editable.port = row.config.port
      editable.username = ''
      editable.from = ''
      editable.recipients = ''
    } else if (row.channel === 'wecom') {
      editable.recipients = ''
    } else if (row.channel === 'webhook') {
      editable.url = ''
    }
    channelForm.setFieldsValue(editable)
  }
  function openBatch() {
    setBatchModal(true)
    batchForm.resetFields()
    batchForm.setFieldsValue({ channels: ['inapp'], enabled: true, digest: false, digest_hour: 9 })
  }

  const hasSubscriptions = subscriptions.some(row => row.source === 'app')

  return <div style={{ width: '100%' }}>
    <div className="workspace-page-heading">
      <Typography.Title level={3}>通知中心</Typography.Title>
      <Typography.Text type="secondary">站内消息、订阅、渠道、投递与设置统一管理。</Typography.Text>
    </div>
    {notice && <Alert type="error" showIcon closable message={notice} onClose={() => setNotice(null)} style={{ marginBottom: 12 }} />}
    <Tabs activeKey={activeTab} onChange={setActiveTab} items={[
      {
        key: 'messages', label: '消息中心', children: <Space direction="vertical" size="middle" style={{ width: '100%' }}>
          <Row gutter={12}>
            {[
              { title: '未读消息', value: stats.unread, tone: 'blue' },
              { title: '今日通知', value: stats.today, tone: 'default' },
              { title: '投递成功', value: stats.delivered, tone: 'green' },
              { title: '投递异常', value: stats.abnormal, tone: 'red' },
            ].map(item => <Col key={item.title} xs={12} md={6}><Card size="small"><Typography.Text type="secondary">{item.title}</Typography.Text><Typography.Title level={3} style={{ margin: 0, color: `var(--app-${item.tone === 'default' ? 'text' : item.tone})` }}>{item.value}</Typography.Title></Card></Col>)}
          </Row>
          <Card title="筛选" size="small">
            <Flex gap={8} wrap>
              <Select allowClear placeholder="事件类型" style={{ width: 180 }} value={filters.event}
                options={Object.entries(EVENTS).map(([value, label]) => ({ value, label }))}
                onChange={event => setFilters(current => ({ ...current, event }))} />
              <Select allowClear placeholder="重要程度" style={{ width: 130 }} value={filters.severity}
                options={Object.entries(SEVERITY).map(([value, label]) => ({ value, label }))}
                onChange={severity => setFilters(current => ({ ...current, severity }))} />
              <Select style={{ width: 130 }} value={filters.read}
                options={[{ value: 'all', label: '全部已读状态' }, { value: 'unread', label: '仅未读' }, { value: 'read', label: '仅已读' }]}
                onChange={read => setFilters(current => ({ ...current, read: read as typeof filters.read }))} />
              <Select style={{ width: 130 }} value={filters.archived}
                options={[{ value: 'all', label: '全部归档状态' }, { value: 'no', label: '未归档' }, { value: 'yes', label: '已归档' }]}
                onChange={archived => setFilters(current => ({ ...current, archived: archived as typeof filters.archived }))} />
              <Select style={{ width: 120 }} value={filters.time}
                options={[{ value: 'all', label: '全部时间' }, { value: 'today', label: '今天' }, { value: '7d', label: '近 7 天' }, { value: '30d', label: '近 30 天' }]}
                onChange={time => setFilters(current => ({ ...current, time: time as typeof filters.time }))} />
              <Button icon={<ReloadOutlined />} loading={loadingMessages} onClick={() => void loadMessages(true)}>刷新</Button>
            </Flex>
          </Card>
          <Card title="站内消息" size="small" extra={<Space wrap>
            <Button size="small" onClick={() => void runAction(markAllRead)}>全部已读</Button>
            <Button size="small" disabled={!selectedRows.length} onClick={() => void runAction(() => bulk('archive'))}>归档</Button>
            <Button size="small" danger disabled={!selectedRows.length} onClick={() => void runAction(bulkClear)}>批量清理</Button>
          </Space>}>
            <Table rowKey="sequence" size="small" loading={loadingMessages} columns={messageColumns}
              dataSource={messages} rowSelection={{ selectedRowKeys: selectedRows, onChange: keys => setSelectedRows(keys) }}
              pagination={false}
              locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无消息" /> }} />
            {hasMore && <Button type="link" style={{ marginTop: 8 }} loading={loadingMessages} onClick={() => void loadMessages(false)}>加载更多</Button>}
          </Card>
        </Space>,
      },
      {
        key: 'subscriptions', label: '订阅规则', children: <Card title="事件与渠道矩阵" size="small" extra={<Space wrap>
          <Button size="small" type="primary" onClick={openBatch}>批量新增规则</Button>
          <Button size="small" disabled={!hasSubscriptions} onClick={() => void runAction(resetSubscriptions)}>恢复默认</Button>
          <Button size="small" icon={<ReloadOutlined />} loading={loading === 'subscriptions'} onClick={() => void loadSubscriptions()}>刷新</Button>
        </Space>}>
          <Alert type="info" showIcon style={{ marginBottom: 12 }} message="同一事件同时存在应用规则与全局规则时应用规则优先，且不会重复发送。" />
          <Table rowKey="event" size="small" pagination={false} dataSource={subscriptions}
            columns={[
              { title: '事件', dataIndex: 'event', render: (value: string) => <Typography.Text>{EVENTS[value] ?? value}</Typography.Text> },
              { title: '规则来源', dataIndex: 'source', width: 100, render: (value: string) => <Tag>{SOURCE_LABEL[value] ?? value}</Tag> },
              { title: '渠道', dataIndex: 'channels', render: (channels: string[]) => <ChannelTags channels={channels ?? []} /> },
              { title: '收件人', dataIndex: 'recipients', render: (value: string[]) => (value ?? []).join('、') || '—' },
              { title: '启用', dataIndex: 'enabled', width: 70, render: (value: boolean, row: SubscriptionRow) => row.source === 'app' ? <Switch size="small" checked={value} onChange={enabled => void runAction(() => saveSubscription({ ...row, enabled }))} /> : <Switch size="small" checked={value} disabled /> },
              { title: '免打扰', dataIndex: 'quiet_start', render: (_: unknown, row: SubscriptionRow) => row.quiet_start || row.quiet_end ? `${minutesToTime(row.quiet_start)}–${minutesToTime(row.quiet_end)}` : '未设置' },
              { title: '摘要', dataIndex: 'digest', width: 70, render: (value: boolean) => value ? '是' : '否' },
              { title: '操作', key: 'actions', width: 130, render: (_: unknown, row: SubscriptionRow) => row.source === 'app' ? <Space size={4} wrap>
                <Button size="small" type="link" onClick={() => { setSubscriptionModal(row); subscriptionForm.setFieldsValue({ channels: row.channels, recipients: joinRecipients(row.recipients), quiet_start: row.quiet_start, quiet_end: row.quiet_end, digest: row.digest, digest_hour: row.digest_hour, enabled: row.enabled }) }}>编辑</Button>
                <Popconfirm title="删除应用规则？" description="删除后回落全局或内置默认。" onConfirm={() => void runAction(() => deleteSubscription(row.event))}><Button size="small" type="link" danger>删除</Button></Popconfirm>
              </Space> : <Typography.Text type="secondary">只读</Typography.Text> },
            ]} />
        </Card>,
      },
      {
        key: 'channels', label: '通知渠道', children: <Card size="small" title="渠道实例" extra={<Space wrap>
          <Button size="small" type="primary" onClick={openNewChannel}>新增外部渠道</Button>
          <Button size="small" icon={<ReloadOutlined />} loading={loading === 'channels'} onClick={() => void loadChannels()}>刷新</Button>
        </Space>}>
          <Table rowKey={row => String(row.id ?? row.channel)} size="small" pagination={false} dataSource={channels}
            columns={[
              { title: '渠道', dataIndex: 'channel', width: 150, render: (value: string) => CHANNELS.find(item => item.value === value)?.label ?? value },
              { title: '名称', dataIndex: 'name', render: (value: string, row: ChannelRow) => row.builtin ? <Tag color="blue">内置</Tag> : value || '未命名' },
              { title: '配置', dataIndex: 'config', render: (config: Record<string, unknown>, row: ChannelRow) => row.channel === 'smtp' ? `${config.host ?? ''}:${config.port ?? ''}` : row.channel === 'webhook' ? String(config.url ?? '') : row.channel === 'wecom' ? `收件人 ${(config.recipients as string[])?.length ?? 0} 个` : '—' },
              { title: '收件人/目标', dataIndex: 'config', render: (config: Record<string, unknown>, row: ChannelRow) => row.channel === 'smtp' || row.channel === 'wecom' ? ((config.recipients as string[]) ?? []).join('、') || '—' : row.channel === 'webhook' ? String(config.url ?? '') : '—' },
              { title: '启用', dataIndex: 'enabled', width: 70, render: (value: boolean) => value ? '是' : '否' },
              { title: '校验', dataIndex: 'verified', width: 90, render: (value: string) => value === 'verified' ? <Tag color="success">已校验</Tag> : value === 'unverified' ? <Tag>未校验</Tag> : <Tag>未知</Tag> },
              { title: '操作', key: 'actions', width: 210, render: (_: unknown, row: ChannelRow) => row.builtin ? <Typography.Text type="secondary">内置渠道，不可删除</Typography.Text> : <Space size={4} wrap>
                <Button size="small" type="link" onClick={() => openEditChannel(row)}>编辑</Button>
                <Button size="small" type="link" icon={<SendOutlined />} onClick={() => void runAction(() => testChannel(row))}>测试</Button>
                <Popconfirm title="删除前请核对引用" onConfirm={() => void runAction(() => inspectReferences(row))}><Button size="small" type="link" danger>删除</Button></Popconfirm>
              </Space> },
            ]} />
        </Card>,
      },
      {
        key: 'deliveries', label: '投递记录', children: <Card size="small" title="投递明细" extra={<Space wrap>
          <Select allowClear placeholder="渠道" style={{ width: 150 }} value={deliveryFilters.channel}
            options={CHANNELS.filter(item => item.value !== 'inapp')}
            onChange={channel => setDeliveryFilters(current => ({ ...current, channel }))} />
          <Select allowClear placeholder="状态" style={{ width: 130 }} value={deliveryFilters.state}
            options={Object.entries(STATE_LABEL).map(([value, item]) => ({ value, label: item.label }))}
            onChange={state => setDeliveryFilters(current => ({ ...current, state }))} />
          <Select allowClear placeholder="事件" style={{ width: 180 }} value={deliveryFilters.event}
            options={Object.entries(EVENTS).map(([value, label]) => ({ value, label }))}
            onChange={event => setDeliveryFilters(current => ({ ...current, event }))} />
          <Select style={{ width: 120 }} value={deliveryFilters.time}
            options={[{ value: 'all', label: '全部时间' }, { value: 'today', label: '今天' }, { value: '7d', label: '近 7 天' }, { value: '30d', label: '近 30 天' }]}
            onChange={time => setDeliveryFilters(current => ({ ...current, time: time as typeof deliveryFilters.time }))} />
          <Button size="small" icon={<ReloadOutlined />} loading={loading === 'deliveries'} onClick={() => void loadDeliveries()}>刷新</Button>
        </Space>}>
          <Table rowKey="sequence" size="small" pagination={{ pageSize: 20 }} loading={loading === 'deliveries'}
            columns={deliveryColumns} dataSource={deliveries}
            locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无投递记录" /> }} />
        </Card>,
      },
      {
        key: 'settings', label: '通知设置', children: <Card size="small" title="默认收件、静默与分级策略" loading={loading === 'settings'}
          extra={<Button size="small" icon={<ReloadOutlined />} onClick={() => void loadSettings()}>刷新</Button>}>
          {settings && <Form form={settingsForm} layout="vertical" initialValues={settings}
            onFinish={values => void runAction(() => saveSettings(values as Settings))}>
            <Form.Item label="默认收件人" name="default_recipients">
              <Select mode="tags" placeholder="输入邮箱或企业微信用户，回车添加" />
            </Form.Item>
            <Form.Item label="收件人组" name="recipient_groups">
              <Select mode="tags" placeholder="输入收件人组名，回车添加" />
            </Form.Item>
            <Row gutter={12}>
              <Col xs={24} md={12}><Form.Item label="时区" name="timezone"><Select options={TIMEZONES.map(value => ({ value, label: value }))} /></Form.Item></Col>
              <Col xs={12} md={6}><Form.Item label="静默开始" name="quiet_start"><Select options={Array.from({ length: 48 }, (_, i) => ({ value: i * 30, label: minutesToTime(i * 30) }))} /></Form.Item></Col>
              <Col xs={12} md={6}><Form.Item label="静默结束" name="quiet_end"><Select options={Array.from({ length: 48 }, (_, i) => ({ value: i * 30, label: minutesToTime(i * 30) }))} /></Form.Item></Col>
            </Row>
            <Row gutter={12}>
              <Col xs={12} md={6}><Form.Item label="工作日通知" name="weekday_enabled" valuePropName="checked"><Switch /></Form.Item></Col>
              <Col xs={12} md={6}><Form.Item label="非工作日通知" name="weekend_enabled" valuePropName="checked"><Switch /></Form.Item></Col>
              <Col xs={12} md={6}><Form.Item label="普通通知" name="severity_normal" valuePropName="checked"><Switch /></Form.Item></Col>
              <Col xs={12} md={6}><Form.Item label="重要通知" name="severity_important" valuePropName="checked"><Switch /></Form.Item></Col>
              <Col xs={12} md={6}><Form.Item label="紧急通知" name="severity_urgent" valuePropName="checked"><Switch /></Form.Item></Col>
              <Col xs={12} md={6}><Form.Item label="紧急通知突破静默" name="urgent_break_quiet" valuePropName="checked"><Switch /></Form.Item></Col>
            </Row>
            <Button type="primary" htmlType="submit">保存设置</Button>
          </Form>}
        </Card>,
      },
    ]} />
    <Drawer title="通知详情" width="min(520px, 100vw)" open={Boolean(detail)} onClose={() => setDetail(null)}>
      {detail && <Space direction="vertical" size="middle" style={{ width: '100%' }}>
        <Flex justify="space-between" align="start"><SeverityTag severity={detail.severity} /><Typography.Text type="secondary">{formatTime(detail.created)}</Typography.Text></Flex>
        <Typography.Title level={4} style={{ margin: 0 }}>{detail.title}</Typography.Title>
        <Typography.Paragraph>{detail.body}</Typography.Paragraph>
        <Descriptions column={1} size="small" title="来源">
          <Descriptions.Item label="事件">{EVENTS[detail.event] ?? detail.event}</Descriptions.Item>
          <Descriptions.Item label="任务">{detail.task_title ?? detail.task ?? '—'}</Descriptions.Item>
          <Descriptions.Item label="候选">{detail.candidate ?? '—'}</Descriptions.Item>
        </Descriptions>
        {detail.link && <Button type="primary" onClick={() => { setDetail(null); onNavigate(detail.link!.path.replace('#', '')) }}>{detail.link.label}</Button>}
        {detail.deliveries?.length ? <>
          <Typography.Text strong>投递明细</Typography.Text>
          {detail.deliveries.map(item => <Card key={item.sequence} size="small"><Descriptions column={1} size="small">
            <Descriptions.Item label="渠道">{CHANNELS.find(ch => ch.value === item.channel)?.label ?? item.channel}</Descriptions.Item>
            <Descriptions.Item label="状态"><Tag color={STATE_LABEL[item.state]?.color}>{STATE_LABEL[item.state]?.label ?? item.state}</Tag></Descriptions.Item>
            <Descriptions.Item label="尝试次数">{item.attempts}</Descriptions.Item>
            <Descriptions.Item label="失败原因">{item.last_error ?? '—'}</Descriptions.Item>
          </Descriptions></Card>)}
        </> : <Typography.Text type="secondary">尚无外部投递记录。</Typography.Text>}
      </Space>}
    </Drawer>
    <Drawer title="投递诊断" width="min(560px, 100vw)" open={Boolean(deliveryDetail)} onClose={() => setDeliveryDetail(null)}>
      {deliveryDetail && <Descriptions column={1} size="small">
        <Descriptions.Item label="通知">{deliveryDetail.title}</Descriptions.Item>
        <Descriptions.Item label="来源">{deliveryDetail.project ?? '—'} / {deliveryDetail.environment ?? '—'}</Descriptions.Item>
        <Descriptions.Item label="关联任务">{deliveryDetail.task ?? '—'}</Descriptions.Item>
        <Descriptions.Item label="候选">{deliveryDetail.candidate ?? '—'}</Descriptions.Item>
        <Descriptions.Item label="渠道">{deliveryDetail.channel_name}（{deliveryDetail.channel}）</Descriptions.Item>
        <Descriptions.Item label="收件人">{(deliveryDetail.recipients ?? []).join('、') || '—'}</Descriptions.Item>
        <Descriptions.Item label="状态">{STATE_LABEL[deliveryDetail.state]?.label ?? deliveryDetail.state}</Descriptions.Item>
        <Descriptions.Item label="创建时间">{formatTime(deliveryDetail.created)}</Descriptions.Item>
        <Descriptions.Item label="发送时间">{formatTime(deliveryDetail.delivered_at)}</Descriptions.Item>
        <Descriptions.Item label="最后尝试">{formatTime(deliveryDetail.last_attempt)}</Descriptions.Item>
        <Descriptions.Item label="下次重试">{deliveryDetail.next_attempt ? formatTime(deliveryDetail.next_attempt) : '—'}</Descriptions.Item>
        <Descriptions.Item label="失败原因">{deliveryDetail.last_error ?? '—'}</Descriptions.Item>
        <Descriptions.Item label="幂等键">{deliveryDetail.idempotency ?? '—'}</Descriptions.Item>
      </Descriptions>}
    </Drawer>
    <Modal title="渠道关联关系" open={Boolean(references)} footer={null} onCancel={() => { setReferences(null); setPendingDeleteChannel(null) }}>
      {references && <>
        <Alert type={references.subscriptions.length || references.pending ? 'warning' : 'success'} showIcon
          message={references.subscriptions.length || references.pending ? '该渠道仍被引用，禁止静默删除' : '该渠道已无引用，可以安全删除'}
          description={references.subscriptions.length ? `引用规则：${references.subscriptions.map(event => EVENTS[event] ?? event).join('、')}` : undefined} />
        {references.pending > 0 && <Typography.Paragraph type="warning">仍有 {references.pending} 条待投递/重试记录引用此渠道。</Typography.Paragraph>}
        <Space style={{ marginTop: 12 }}>
          <Button type="primary" danger disabled={Boolean(references.subscriptions.length || references.pending || !pendingDeleteChannel)}
            onClick={() => pendingDeleteChannel && void runAction(() => deleteChannel(pendingDeleteChannel))}>确认删除</Button>
          <Button onClick={() => { setReferences(null); setPendingDeleteChannel(null) }}>取消</Button>
        </Space>
      </>}
    </Modal>
    <Modal title={channelModal.editing ? '编辑渠道实例' : '新增外部渠道'} open={channelModal.open}
      onCancel={() => setChannelModal({ open: false })} onOk={() => channelForm.submit()} destroyOnHidden>
      <Form form={channelForm} layout="vertical" onFinish={values => void runAction(() => saveChannel(values))}
        initialValues={{ channel: 'smtp', enabled: true, port: 587 }}>
        <Form.Item name="channel" label="渠道类型" rules={[{ required: true }]}>
          <Select options={CHANNELS.filter(item => item.value !== 'inapp')} disabled={Boolean(channelModal.editing)} />
        </Form.Item>
        <Form.Item name="name" label="实例名称" rules={[{ required: true }]}><Input maxLength={80} /></Form.Item>
        <Form.Item noStyle shouldUpdate={(prev, next) => prev.channel !== next.channel}>
          {({ getFieldValue }) => {
            const channel = getFieldValue('channel') as string
            if (channel === 'smtp') return <>
              <Form.Item name="host" label="SMTP 主机" rules={[{ required: true }]}><Input /></Form.Item>
              <Form.Item name="port" label="端口" rules={[{ required: true }]}><InputNumber min={1} max={65535} style={{ width: '100%' }} /></Form.Item>
              <Form.Item name="username" label="用户名" rules={[{ required: !channelModal.editing, message: '请输入 SMTP 用户名' }]}><Input placeholder={channelModal.editing ? '留空则沿用现有用户名' : undefined} /></Form.Item>
              <Form.Item name="from" label="发件人" rules={[{ required: !channelModal.editing, message: '请输入发件人邮箱' }]}><Input placeholder={channelModal.editing ? '留空则沿用现有发件人' : undefined} /></Form.Item>
              <Form.Item name="recipients" label="收件人（每行一个）" rules={[{ required: true }]}><Input.TextArea rows={4} /></Form.Item>
            </>
            if (channel === 'wecom') return <Form.Item name="recipients" label="收件人（每行一个）" rules={[{ required: true }]}><Input.TextArea rows={4} /></Form.Item>
            if (channel === 'webhook') return <Form.Item name="url" label="HTTPS Webhook 地址" rules={[{ required: true }]}><Input /></Form.Item>
            return null
          }}
        </Form.Item>
        <Form.Item name="enabled" label="启用" valuePropName="checked"><Switch /></Form.Item>
      </Form>
    </Modal>
    <Modal title="批量新增应用规则" open={batchModal}
      onCancel={() => setBatchModal(false)} onOk={() => batchForm.submit()} destroyOnHidden>
      <Form form={batchForm} layout="vertical"
        initialValues={{ channels: ['inapp'], enabled: true, digest: false, digest_hour: 9 }}
        onFinish={values => void runAction(() => saveBatch(values))}>
        <Form.Item name="events" label="事件（可多选）" rules={[{ required: true, message: '请选择事件' }]}>
          <Select mode="multiple" options={Object.entries(EVENTS).map(([value, label]) => ({ value, label }))} />
        </Form.Item>
        <Form.Item name="channels" label="通知渠道" rules={[{ required: true }]}>
          <Select mode="multiple" options={CHANNELS} />
        </Form.Item>
        <Form.Item name="recipients" label="收件人（每行一个）"><Input.TextArea rows={4} /></Form.Item>
        <Form.Item name="enabled" label="启用" valuePropName="checked"><Switch /></Form.Item>
        <Form.Item name="digest" label="每日摘要" valuePropName="checked"><Switch /></Form.Item>
        <Form.Item name="digest_hour" label="摘要小时"><InputNumber min={0} max={23} /></Form.Item>
      </Form>
    </Modal>
    <Modal title="编辑订阅规则" open={Boolean(subscriptionModal)} onCancel={() => setSubscriptionModal(null)}
      onOk={() => subscriptionForm.submit()} destroyOnHidden>
      {subscriptionModal && <Form form={subscriptionForm} layout="vertical"
        initialValues={{ channels: subscriptionModal.channels, recipients: joinRecipients(subscriptionModal.recipients), quiet_start: subscriptionModal.quiet_start, quiet_end: subscriptionModal.quiet_end, digest: subscriptionModal.digest, digest_hour: subscriptionModal.digest_hour, enabled: subscriptionModal.enabled }}
        onFinish={values => void runAction(() => saveSubscription({
          ...subscriptionModal, channels: values.channels, recipients: splitRecipients(values.recipients),
          quiet_start: values.quiet_start ?? 0, quiet_end: values.quiet_end ?? 0,
          digest: values.digest, digest_hour: values.digest_hour, enabled: values.enabled,
        }))}>
        <Alert type="info" showIcon style={{ marginBottom: 12 }} message={`${EVENTS[subscriptionModal.event] ?? subscriptionModal.event} · 当前来源：${SOURCE_LABEL[subscriptionModal.source]}`} />
        <Form.Item name="channels" label="通知渠道" rules={[{ required: true }]}><Select mode="multiple" options={CHANNELS} /></Form.Item>
        <Form.Item name="recipients" label="收件人（每行一个）"><Input.TextArea rows={4} /></Form.Item>
        <Row gutter={12}>
          <Col span={12}><Form.Item label="静默开始" name="quiet_start"><Select options={Array.from({ length: 48 }, (_, i) => ({ value: i * 30, label: minutesToTime(i * 30) }))} /></Form.Item></Col>
          <Col span={12}><Form.Item label="静默结束" name="quiet_end"><Select options={Array.from({ length: 48 }, (_, i) => ({ value: i * 30, label: minutesToTime(i * 30) }))} /></Form.Item></Col>
        </Row>
        <Form.Item name="enabled" label="启用" valuePropName="checked"><Switch /></Form.Item>
        <Form.Item name="digest" label="每日摘要" valuePropName="checked"><Switch /></Form.Item>
        <Form.Item name="digest_hour" label="摘要小时"><InputNumber min={0} max={23} /></Form.Item>
      </Form>}
    </Modal>
  </div>
}
