import {test} from 'node:test'
import assert from 'node:assert/strict'
import {capabilityLabel,diskView,hostState,serviceCounts,serviceState} from './hostops-view.mjs'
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
test('service counts group visible reports by status',()=>{
  const services = [
    'running', 'running', 'loaded_idle', 'last_exit_failed',
    'unknown', 'unsupported', 'future_state', 'not_visible',
  ].map(state => ({state}))
  assert.deepEqual(serviceCounts(services), {running:2,idle:1,abnormal:4})
})
test('service counts distinguish missing reports from all-invisible reports',()=>{
  assert.equal(serviceCounts(), null)
  assert.equal(serviceCounts([]), null)
  assert.deepEqual(serviceCounts([{state:'not_visible'}]), {running:0,idle:0,abnormal:0})
})
test('agent operation identifiers have Chinese display labels',()=>{
  assert.equal(capabilityLabel('host.health'), '宿主机健康检查')
  assert.equal(capabilityLabel('service.inventory'), '服务清单')
  assert.equal(capabilityLabel('agent.snapshot'), 'Agent 状态快照')
  assert.equal(capabilityLabel('future.operation'), '未知能力')
})
test('disk display rejects absent or malformed telemetry',()=>{
  assert.equal(diskView(null),null)
  assert.equal(diskView({total_bytes:0,used_bytes:0,free_bytes:0}),null)
  assert.equal(diskView({total_bytes:100,used_bytes:101,free_bytes:0}),null)
  assert.deepEqual(diskView({total_bytes:2**30,used_bytes:2**29,free_bytes:2**29}),{percent:50,free:'0.5',total:'1.0'})
})


test('Agent management moves to navigation without expanding permissions', async () => {
  const {readFile} = await import('node:fs/promises')
  const main = await readFile(new URL('./main.tsx', import.meta.url), 'utf8')
  const pool = await readFile(new URL('./AgentPool.tsx', import.meta.url), 'utf8')
  const host = await readFile(new URL('./HostOpsPage.tsx', import.meta.url), 'utf8')
  const settings = main.slice(main.indexOf('<section className="foundation-settings-page"'),main.indexOf(" : page === 'workspace' ? ("))
  const status = main.slice(main.indexOf("{key:'overview', label:'运行概览'"), main.indexOf("...(capabilities?.application_agent === true ? [{key:'project'"))
  const view = pool.slice(pool.indexOf('export function AgentProjectStatus'), pool.indexOf('export function AgentPool'))
  assert.ok(main.includes("key: 'agents', label: 'Agent 管理'"))
  assert.ok(main.includes("key: 'network', label: '网络管理'"))
  assert.ok(main.includes("const showGitHubBudget = capabilities?.application_agent === true || capabilities?.host_management === true"))
  assert.ok(main.includes("(item.key !== 'network' || showGitHubBudget)"))
  assert.ok(main.includes("const showHostOps = capabilities?.host_management === true || capabilities?.host_diagnostics === true"))
  assert.ok(main.includes("(item.key !== 'hostops' || showHostOps)"))
  assert.ok(status.includes("capabilities?.application_agent === true ? <><AgentProjectStatus load={signal => api('/api/hostops/v1/agent-pool/project', {signal})}"))
  assert.ok(status.includes('<SessionHistory'))
  assert.ok(status.includes("api('/api/sessions', {signal})"))
  assert.ok(status.includes("'/api/sessions/takeover?execution=' + execution"))
  const overview = status.replace(/<SessionHistory[\s\S]*?\/>/, '')
  assert.ok(!['method:', '.act(', '.save(', '<Form'].some(value => (view + overview).includes(value)))
  assert.ok(!status.includes("agent-pool/project', {method") && !status.includes('.act(') && !status.includes('.save('))
  assert.ok(view.includes('setSnapshot(null)'))
  assert.ok(view.includes('setSelectedExecution'))
  assert.ok(view.includes('project.logs.filter(l=>l.execution===current.id)'))
  assert.ok(!view.includes('<strong>未上报</strong>'))
  assert.ok(view.includes('最近执行事件'))
  assert.ok(view.includes('e.quota_windows'))
  assert.ok(view.includes('额度记录已过期'))
  assert.ok(view.includes('额度查询暂不可用'))
  assert.ok(!view.includes('<Table'))
  const schedule = pool.slice(pool.indexOf('export function AgentPool'), pool.indexOf('type BudgetWindow'))
  assert.ok(schedule.includes('dataSource={project.executions}'))
  assert.ok(schedule.includes('dataSource={project.logs}'))
  assert.ok(view.includes('controller.abort(); window.clearTimeout(timer)'))
  assert.ok(main.includes("...(capabilities?.application_agent === true ? [{key:'project'"))
  assert.ok(main.includes("...(capabilities?.host_management === true ? [{key:'pool'"))
  assert.ok(main.includes("activeAgentTab === 'pool' ? <AgentPool key=\"pool\""))
  assert.ok(main.includes("activeAgentTab === 'project' ? capabilities?.application_agent === true && <AgentPool key=\"project\""))
  assert.ok(main.includes("(requestedPage === 'network' && !showGitHubBudget)"))
  assert.ok(main.includes("load={signal => api('/api/hostops/v1/agent-pool/github-budget', {signal})}"))
  assert.ok(!settings.includes('AgentPool') && !settings.includes('AgentProjectStatus') && !settings.includes('GitHubBudget'))
  assert.ok(settings.includes('FoundationVersionPanel'))
  assert.ok(main.includes('readVersionBoundGuide('))
  assert.ok(main.includes("api<ProjectInfo>('/api/v1/project-info',{signal})"))
  assert.ok(main.includes('searchStale={displayedTasks?.stale??true}'))
  assert.ok(main.includes('<DevelopmentTasksPage data={displayedTasks}'))
  assert.ok(main.includes("page === 'settings'"))
  assert.ok(!host.includes('AgentPool') && !host.includes('agentApi'))
  assert.ok(pool.includes('删除应用') && pool.includes('删除来源') && pool.includes('切换为 Gitea'))
  assert.ok(pool.includes("action:'application_control'") && pool.includes("action:'source_control'"))
  assert.ok(pool.includes("value:'gitea'") || pool.includes('gitea:'))
  assert.ok(host.includes("const tab = canManage ? selectedTab : 'overview'"))
  assert.ok(host.includes("].filter(item => canManage || item.key === 'overview')"))
})

test('service detail is read-only and scoped by host and service id',async()=>{
  const {readFile}=await import('node:fs/promises')
  const source=await readFile(new URL('./HostOpsPage.tsx',import.meta.url),'utf8')
  assert.ok(source.includes('hosts.find(h=>h.host_id===selectedService?.hostId)'))
  assert.ok(source.includes('detailHost?.snapshot?.services.find(s=>s.service_id===selectedService?.serviceId)'))
  assert.ok(source.includes('setSelectedService(null)'))
  const drawer=source.slice(source.indexOf('<Drawer title="服务详情'),source.indexOf('</Drawer>'))
  assert.ok(drawer.includes('canManage&&<Button'))
  assert.ok(!drawer.includes('serviceApi.action'))
})

test('detail drawers use the frozen responsive 460px width across modules',async()=>{
  const {readFile}=await import('node:fs/promises')
  for(const name of ['main.tsx','HostOpsTasks.tsx','HostServiceConsole.tsx','OperationsPage.tsx']){
    const source=await readFile(new URL('./'+name,import.meta.url),'utf8')
    const drawers=source.match(/<Drawer\b[^\n]*>/g)??[]
    assert.ok(drawers.length,name)
    for(const drawer of drawers)assert.ok(drawer.includes('width="min(460px,100vw)"'),name+': '+drawer)
  }
})
