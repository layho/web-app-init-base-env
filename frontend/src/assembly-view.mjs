const PAGE_SIZE = 8
const CHANNELS = ['smtp', 'wecom', 'webhook']
const TAKEOVER_KEYS = ['task', 'state', 'checkpoint', 'summary', 'head', 'cursor']

function text(value) {
  return typeof value === 'string' ? value : ''
}

export function sessionPage(payload, page = 1) {
  if (!payload || payload.available === false) return {state: 'unavailable', rows: [], page: 1, pages: 0}
  if (!Array.isArray(payload.sessions)) return {state: 'unknown', rows: [], page: 1, pages: 0}
  if (payload.sessions.length === 0) return {state: 'empty', rows: [], page: 1, pages: 0}
  const pages = Math.ceil(payload.sessions.length / PAGE_SIZE)
  const current = Number.isInteger(page) ? Math.min(Math.max(page, 1), pages) : 1
  const rows = payload.sessions.slice((current - 1) * PAGE_SIZE, current * PAGE_SIZE).map(row => ({
    execution: Number.isInteger(row?.execution) && row.execution > 0 ? row.execution : null,
    task: text(row?.task),
    state: text(row?.state),
    outcome: text(row?.outcome),
    agent: text(row?.agent),
    session: text(row?.session),
    checkpoint: text(row?.checkpoint),
    summary: text(row?.summary),
    checkpoints: Array.isArray(row?.checkpoints) ? row.checkpoints.length : null,
  }))
  return {state: 'ready', rows, page: current, pages}
}

const CHECKPOINT_KEYS = ['at', 'stage', 'summary', 'head', 'workspace', 'next_action', 'external_wait', 'side_effects', 'acceptance']

function optional(value) {
  if (value == null || value === '') return ''
  if (typeof value === 'string') return value
  if (typeof value === 'number' && Number.isFinite(value)) return String(value)
  return '未知'
}

function unknownTakeover() {
  return {state: 'unknown', fields: [], messages: [], checkpoints: []}
}

export function takeoverView(body) {
  if (!body || typeof body !== 'object' || Array.isArray(body)) return unknownTakeover()
  if ('recent_messages' in body && !Array.isArray(body.recent_messages)) return unknownTakeover()
  if ('recent_checkpoints' in body && !Array.isArray(body.recent_checkpoints)) return unknownTakeover()
  const present = TAKEOVER_KEYS.filter(key => Object.prototype.hasOwnProperty.call(body, key))
  if (present.length === 0) return unknownTakeover()
  const fields = present.map(key => {
    const value = body[key]
    return {key, value: typeof value === 'string' || (typeof value === 'number' && Number.isFinite(value)) ? String(value) : '未知'}
  })
  const messages = (body.recent_messages ?? []).map(row => ({
    role: text(row?.role) || '未知',
    kind: text(row?.kind) || '未知',
    summary: text(row?.summary),
    eventId: optional(row?.event_id),
    head: optional(row?.head),
    pull: optional(row?.pull),
    receipt: optional(row?.receipt),
  }))
  const checkpoints = []
  for (const row of body.recent_checkpoints ?? []) {
    if (!row || typeof row !== 'object' || Array.isArray(row)) return unknownTakeover()
    const projected = {}
    for (const key of CHECKPOINT_KEYS) projected[key] = optional(row[key])
    checkpoints.push(projected)
  }
  return {state: 'ready', fields, messages, checkpoints}
}

export function quietWindow(start, end) {
  if (!Number.isInteger(start) || !Number.isInteger(end) || start < 0 || end < 0 || start > 1440 || end > 1440) return '未知'
  if (!start || !end || start === end) return '未设置'
  const clock = value => `${String(Math.floor(value / 60)).padStart(2, '0')}:${String(value % 60).padStart(2, '0')}`
  return `${clock(start)}–${clock(end)}`
}

export function subscriptionUpdateNote(updates, state) {
  if (updates === 'unknown') return '订阅是否可修改：未知。'
  if (updates === 'supported') {
    return state === 'ready'
      ? '订阅写入已接通。本页只展示这些记录，不在这里改开关。'
      : '订阅写入已接通。尚未配置订阅，因此没有可切换的记录。'
  }
  return '订阅变更未接通。当前传输不能调用公共通知服务的写入接口，本页不提供开关。'
}

export function subscriptionRows(payload) {
  const named = payload?.subscription_updates === 'unsupported' ? 'unsupported'
    : payload?.subscription_updates === 'supported' ? 'supported' : null
  if (!payload || payload.available === false) {
    return {state: 'unavailable', rows: [], updates: named === 'unsupported' ? 'unsupported' : 'unavailable'}
  }
  if (!Array.isArray(payload.subscriptions)) return {state: 'unknown', rows: [], updates: named ?? 'unknown'}
  const updates = named ?? 'unknown'
  const rows = payload.subscriptions.map(row => ({
    event: text(row?.event),
    enabled: typeof row?.enabled === 'boolean' ? row.enabled : null,
    quietStart: Number.isInteger(row?.quiet_start) ? row.quiet_start : null,
    quietEnd: Number.isInteger(row?.quiet_end) ? row.quiet_end : null,
    digest: typeof row?.digest === 'boolean' ? row.digest : null,
  })).filter(row => row.event)
  return {state: rows.length ? 'ready' : 'empty', rows, updates}
}

export function channelRows(payload) {
  if (!payload || payload.available === false) return {state: 'unavailable', rows: []}
  if (!Array.isArray(payload.channels)) return {state: 'unknown', rows: []}
  const known = new Map(payload.channels.filter(row => CHANNELS.includes(row?.channel)).map(row => [row.channel, row]))
  return {
    state: 'ready',
    rows: CHANNELS.map(channel => {
      const row = known.get(channel)
      if (!row) return {channel, name: '', enabled: null, verified: 'unknown', configured: false, present: false}
      return {
        channel,
        name: text(row.name),
        enabled: typeof row.enabled === 'boolean' ? row.enabled : null,
        verified: row.verified === 'verified' || row.verified === 'unverified' ? row.verified : 'unknown',
        configured: row.configured === true,
        present: true,
      }
    }),
  }
}

export function credentialEntry() {
  return {
    connected: false,
    acceptsSecret: false,
    status: 'unknown',
    slots: [
      {slot: 'web_pat', label: 'Web 凭据', status: 'unknown'},
      {slot: 'forge_pat', label: 'Forge 凭据', status: 'unknown'},
      {slot: 'macci_pat', label: 'CI 凭据', status: 'unknown'},
    ],
  }
}

export function qualityEvidence(hostManagement) {
  if (hostManagement === true) return {state: 'linked', detail: '模块摘要与授权策略在宿主机管理中。摘要未核对前不视为通过。'}
  return {state: 'unknown', detail: '当前没有宿主管理权限，本页不显示示例摘要。'}
}
