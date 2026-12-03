import {test} from 'node:test'
import assert from 'node:assert/strict'
import {hostState,serviceState,diskView} from './hostops-view.mjs'
test('missing and stale heartbeats never render as online',()=>{
  assert.equal(hostState(undefined).color,'default')
  assert.equal(hostState('stale').color,'warning')
  assert.equal(hostState('online').color,'success')
})
test('invisible or failed services are not healthy',()=>{
  assert.equal(serviceState('not_visible').color,'default')
  assert.equal(serviceState('last_exit_failed').color,'error')
  assert.equal(serviceState('running').color,'success')
})
test('disk display rejects absent or malformed telemetry',()=>{
  assert.equal(diskView(null),null)
  assert.equal(diskView({total_bytes:0,used_bytes:0,free_bytes:0}),null)
  assert.equal(diskView({total_bytes:100,used_bytes:101,free_bytes:0}),null)
  assert.deepEqual(diskView({total_bytes:2**30,used_bytes:2**29,free_bytes:2**29}),{percent:50,free:'0.5',total:'1.0'})
})


test('Agent status entry is independent of mutation grants; project reads remain scoped', async () => {
  const {readFile} = await import('node:fs/promises')
  const main = await readFile(new URL('./main.tsx', import.meta.url), 'utf8')
  const pool = await readFile(new URL('./AgentPool.tsx', import.meta.url), 'utf8')
  const status = main.slice(main.indexOf(" : settingsTab === 'agent-status' ?"), main.indexOf(" : settingsTab === 'agent' ?"))
  const view = pool.slice(pool.indexOf('export function AgentProjectStatus'), pool.indexOf('export function AgentPool'))
  assert.ok(main.includes("onClick={() => setSettingsTab('agent-status')}>Agent 状态</Button>"))
  assert.ok(status.includes("capabilities?.application_agent === true ? <AgentProjectStatus load={signal => api('/api/hostops/v1/agent-pool/project', {signal})}"))
  assert.ok(!['method:', '.act(', '.save(', '<Button', '<Form'].some(value => (view + status).includes(value)))
  assert.ok(view.includes('setSnapshot(null)'))
  assert.ok(view.includes('controller.abort(); window.clearTimeout(timer)'))
  assert.ok(main.includes("navigation={navigation.filter(item => item.key !== 'hostops' || showHostOps)}"))
  assert.ok(main.includes("const showHostOps = capabilities?.host_management === true || capabilities?.host_diagnostics === true"))
  const host = await readFile(new URL('./HostOpsPage.tsx', import.meta.url), 'utf8')
  assert.ok(host.includes("const tab = canManage ? selectedTab : 'overview'"))
  assert.ok(host.includes("].filter(item => canManage || item.key === 'overview')"))
  assert.ok(main.includes("capabilities?.application_agent === true && <Button type={settingsTab === 'agent'"))
})
