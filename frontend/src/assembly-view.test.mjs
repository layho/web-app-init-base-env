import assert from 'node:assert/strict'
import test from 'node:test'
import {channelRows, credentialEntry, qualityEvidence, quietWindow, sessionPage, subscriptionRows, subscriptionUpdateNote, takeoverView} from './assembly-view.mjs'

test('session history pages the real list and refuses a missing payload', () => {
  const sessions = Array.from({length: 9}, (_, index) => ({execution: index + 1, task: '任务 ' + (index + 1), state: 'leased', checkpoints: []}))
  const first = sessionPage({available: true, sessions}, 1)
  assert.equal(first.state, 'ready')
  assert.equal(first.pages, 2)
  assert.equal(first.rows.length, 8)
  assert.equal(first.rows[0].execution, 1)
  const last = sessionPage({available: true, sessions}, 99)
  assert.equal(last.page, 2)
  assert.deepEqual(last.rows.map(row => row.execution), [9])
  assert.equal(sessionPage({available: true, sessions}, 0).page, 1)
  assert.equal(sessionPage({available: false, sessions: []}).state, 'unavailable')
  assert.equal(sessionPage({available: true, sessions: null}).state, 'unknown')
  assert.equal(sessionPage({available: true, sessions: []}).state, 'empty')
})

test('takeover summary keeps public fields and drops destinations', () => {
  const view = takeoverView({
    task: 'W08', state: 'leased', checkpoint: 'review', summary: '已记录', head: 'abc', cursor: 4,
    url: 'https://secret.example/hook', token: 'should-not-appear', password: 'nope',
    recent_messages: [{role: 'agent', kind: 'summary', summary: '公开摘要', secret: 'hidden'}],
  })
  assert.equal(view.state, 'ready')
  assert.deepEqual(view.fields.map(field => field.key), ['task', 'state', 'checkpoint', 'summary', 'head', 'cursor'])
  assert.equal(view.messages[0].summary, '公开摘要')
  assert.equal(view.checkpoints.length, 0)
  assert.equal(JSON.stringify(view).includes('secret.example'), false)
  assert.equal(JSON.stringify(view).includes('should-not-appear'), false)
  assert.equal(JSON.stringify(view).includes('hidden'), false)
  assert.equal(takeoverView(['not-an-object']).state, 'unknown')
  assert.equal(takeoverView(null).state, 'unknown')
  assert.equal(takeoverView({url: 'https://secret.example'}).state, 'unknown')
  assert.equal(takeoverView({task: 'W08', recent_checkpoints: 'nope'}).state, 'unknown')
  const resumed = takeoverView({
    task: 'W08', state: 'leased', checkpoint: 'review', summary: '已记录', head: 'abc', cursor: 4,
    recent_checkpoints: [{
      at: 10, stage: 'turn_started', summary: '第一轮', head: 'c'.repeat(40),
      workspace: '/tmp/ws/t1', next_action: 'run macci', external_wait: 'macci',
      side_effects: 'commit', acceptance: 'exact receipt', token: 'drop-me',
    }],
    recent_messages: [{role: 'agent', kind: 'reply', summary: '完成', event_id: 'ev-1', head: 'a'.repeat(40), pull: 42, receipt: 'macci-ok', secret: 'nope'}],
  })
  assert.equal(resumed.state, 'ready')
  assert.equal(resumed.checkpoints[0].next_action, 'run macci')
  assert.equal(resumed.checkpoints[0].workspace, '/tmp/ws/t1')
  assert.equal(resumed.messages[0].eventId, 'ev-1')
  assert.equal(resumed.messages[0].pull, '42')
  assert.equal(JSON.stringify(resumed).includes('drop-me'), false)
  assert.equal(JSON.stringify(resumed).includes('nope'), false)
})

test('subscriptions and channels stay unknown until the payload has the real shape', () => {
  assert.equal(subscriptionRows({available: false, subscriptions: []}).updates, 'unavailable')
  assert.equal(subscriptionRows({available: false, subscription_updates: 'unsupported', subscriptions: []}).updates, 'unsupported')
  assert.equal(quietWindow(0, 0), '未设置')
  assert.equal(quietWindow(1320, 420), '22:00–07:00')
  assert.equal(quietWindow(null, 60), '未知')
  assert.equal(subscriptionRows({available: true, subscriptions: [{event: 'macci_failed', enabled: true, quiet_start: 0, quiet_end: 0, digest: false}]}).updates, 'unknown')
  const held = subscriptionRows({available: true, subscription_updates: 'unsupported', subscriptions: []})
  assert.equal(held.state, 'empty')
  assert.equal(held.updates, 'unsupported')
  assert.equal(subscriptionRows({available: true}).state, 'unknown')
  const open = subscriptionRows({available: true, subscription_updates: 'supported', subscriptions: []})
  assert.equal(open.state, 'empty')
  assert.equal(open.updates, 'supported')
  assert.equal(subscriptionUpdateNote('supported', 'empty'), '订阅写入已接通。尚未配置订阅，因此没有可切换的记录。')
  assert.equal(subscriptionUpdateNote('supported', 'ready'), '订阅写入已接通。本页只展示这些记录，不在这里改开关。')
  assert.equal(subscriptionUpdateNote('unknown', 'empty'), '订阅是否可修改：未知。')
  assert.equal(subscriptionUpdateNote('unsupported', 'empty'), '订阅变更未接通。当前传输不能调用公共通知服务的写入接口，本页不提供开关。')
  assert.equal(channelRows({available: false, channels: []}).state, 'unavailable')
  assert.equal(channelRows({available: true}).state, 'unknown')
  const rows = channelRows({available: true, channels: [
    {channel: 'smtp', name: 'mail', enabled: true, verified: 'verified', configured: true, url: 'https://secret.example'},
    {channel: 'other', name: 'ignored', configured: true},
  ]})
  assert.equal(rows.rows.length, 3)
  assert.equal(rows.rows[0].present, true)
  assert.equal(rows.rows[1].present, false)
  assert.equal(rows.rows[1].channel, 'wecom')
  assert.equal(JSON.stringify(rows).includes('secret.example'), false)
  assert.equal(JSON.stringify(rows).includes('ignored'), false)
})

test('credential navigation does not accept a secret and quality evidence stays unknown without host management', () => {
  const entry = credentialEntry()
  assert.equal(entry.connected, false)
  assert.equal(entry.acceptsSecret, false)
  assert.equal(entry.status, 'unknown')
  assert.deepEqual(entry.slots.map(slot => slot.status), ['unknown', 'unknown', 'unknown'])
  assert.equal(qualityEvidence(false).state, 'unknown')
  assert.equal(qualityEvidence(undefined).state, 'unknown')
  assert.equal(qualityEvidence(true).state, 'linked')
})
