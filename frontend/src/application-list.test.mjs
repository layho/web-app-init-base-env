import assert from 'node:assert/strict'
import test from 'node:test'
import {readFile} from 'node:fs/promises'
import {
  applicationDetailFacts,
  applicationRegisterChange,
  applicationRegisterFailure,
  boundLifecycleFact,
  lifecycleSummaryFact,
  applicationAuthorizationStats,
  applicationStatus,
  filterApplications,
  NOT_COLLECTED,
} from './application-list.ts'

const rows = [
  {project: 'demo', repository: 'example/demo', environment: 'preview', enrolled: 0, suspended: 0},
  {project: 'panel', repository: 'example/panel', environment: 'main', enrolled: 1, suspended: 0},
  {project: 'probe', repository: 'example/probe', environment: 'preview', enrolled: 1, suspended: 1},
]
const grants = [
  {project: 'panel', environment: 'main', agent: 'grok'},
  {project: 'panel', environment: 'preview', agent: 'codex'},
  {project: 'probe', environment: 'preview', agent: 'codex'},
]

test('authorization status comes from enrolled and suspended', () => {
  assert.equal(applicationStatus(rows[0]), 'pending')
  assert.equal(applicationStatus(rows[1]), 'enrolled')
  assert.equal(applicationStatus(rows[2]), 'suspended')
})

test('authorization stats leave online uncollected for an empty list', () => {
  assert.deepEqual(applicationAuthorizationStats([]), {total: 0, enrolled: 0, pending: 0, suspended: 0, online: null})
})

test('authorization stats count a partial list and leave online uncollected', () => {
  const stats = applicationAuthorizationStats([
    rows[0],
    {...rows[1], enrolled: 1, suspended: 1, domain: null, app_version: '', foundation_version: null},
  ])
  assert.deepEqual(stats, {total: 2, enrolled: 0, pending: 1, suspended: 1, online: null})
})

test('authorization stats count a complete registration list and leave online uncollected', () => {
  assert.deepEqual(applicationAuthorizationStats(rows), {total: 3, enrolled: 1, pending: 1, suspended: 1, online: null})
})

test('search uses project, repository, environment, and granted agents', () => {
  assert.deepEqual(filterApplications(rows, grants, 'demo', 'all').map(row => row.project), ['demo'])
  assert.deepEqual(filterApplications(rows, grants, 'Example/Panel', 'all').map(row => row.project), ['panel'])
  assert.deepEqual(filterApplications(rows, grants, 'grok', 'all').map(row => row.project), ['panel'])
  assert.deepEqual(filterApplications(rows, grants, 'preview', 'enrolled').map(row => row.project), [])
  assert.deepEqual(filterApplications(rows, grants, '', 'pending').map(row => row.project), ['demo'])
  assert.deepEqual(filterApplications(rows, grants, '  ', 'suspended').map(row => row.project), ['probe'])
  assert.deepEqual(filterApplications(rows, grants, 'app.example.com', 'all'), [])
  assert.deepEqual(filterApplications(rows, grants, NOT_COLLECTED, 'all'), [])
})

test('detail shows collected authorization fields and marks missing domain and version', () => {
  const pending = applicationDetailFacts(rows[0], grants)
  assert.equal(pending.domain, NOT_COLLECTED)
  assert.equal(pending.appVersion, NOT_COLLECTED)
  assert.equal(pending.foundationVersion, NOT_COLLECTED)
  assert.equal(pending.runningSha, NOT_COLLECTED)
  assert.equal(pending.currentTask, NOT_COLLECTED)
  assert.equal(pending.observedAt, NOT_COLLECTED)
  assert.equal(pending.status, '待登记')
  assert.deepEqual(pending.agents, [])
  assert.equal(pending.repository, 'example/demo')

  const granted = applicationDetailFacts(rows[1], grants)
  assert.deepEqual(granted.agents, ['grok'])
  assert.equal(granted.status, '已登记')
  assert.equal(granted.environment, 'main')

  const present = applicationDetailFacts({
    ...rows[1],
    domain: ' panel.example ',
    app_version: '1.2.3',
    foundation_version: '',
  }, grants)
  assert.equal(present.domain, 'panel.example')
  assert.equal(present.appVersion, '1.2.3')
  assert.equal(present.foundationVersion, NOT_COLLECTED)
})

test('register change uses only the existing registration fields', () => {
  const change = applicationRegisterChange({project: ' forge ', environment: 'preview', repository: ' Example/Forge '})
  assert.deepEqual(change, {action: 'application', values: {project: 'forge', environment: 'preview', repository: 'Example/Forge'}})
  assert.deepEqual(Object.keys(change.values), ['project', 'environment', 'repository'])
  assert.equal(applicationRegisterFailure('project repository differs from its registration'), 'project repository differs from its registration')
  assert.equal(applicationRegisterFailure('  '), '登记没有完成。请核对应用标识、环境和仓库。')
})

test('lifecycle summary labels the stored state and the read failures', () => {
  assert.equal(lifecycleSummaryFact({code: 'ok', state: 'active'}), 'active')
  assert.equal(lifecycleSummaryFact(null, 'lifecycle_record_missing'), '无记录')
  assert.equal(lifecycleSummaryFact(null, 'stale_generation'), '旧代次')
  assert.equal(lifecycleSummaryFact(null, 'invalid credential'), '无权限')
  assert.equal(lifecycleSummaryFact(null, 'Agent 服务拒绝了当前实例的授权'), '无权限')
})

test('lifecycle fact stays on the open project, environment, and generation', () => {
  const slowA = {project: 'alpha', environment: 'preview', generation: 1, fact: 'alpha-ready'}
  const openA = {project: 'alpha', environment: 'preview', generation: 1}
  assert.equal(boundLifecycleFact(openA, slowA), 'alpha-ready')
  assert.equal(boundLifecycleFact({project: 'beta', environment: 'preview', generation: 1}, slowA), '无记录')
  assert.equal(boundLifecycleFact({project: 'alpha', environment: 'main', generation: 1}, slowA), '无记录')
  assert.equal(boundLifecycleFact({project: 'alpha', environment: 'preview', generation: 2}, slowA), '无记录')
  assert.equal(boundLifecycleFact(null, slowA), '无记录')
  const nextB = {project: 'beta', environment: 'preview', generation: 2, fact: 'beta-next'}
  assert.equal(boundLifecycleFact({project: 'beta', environment: 'preview', generation: 2}, nextB), 'beta-next')
  assert.equal(boundLifecycleFact(openA, nextB), '无记录')
})

test('application page wires search, status, and read-only detail to the pool API', async () => {
  const pool = await readFile(new URL('./AgentPool.tsx', import.meta.url), 'utf8')
  const main = await readFile(new URL('./main.tsx', import.meta.url), 'utf8')
  const list = pool.slice(pool.indexOf("section === 'applications' ?"), pool.indexOf(': <Card title="应用授权"'))
  assert.ok(list.includes('aria-label="搜索应用"'))
  assert.ok(list.includes('aria-label="应用状态"'))
  assert.ok(list.includes('没有匹配的应用'))
  assert.ok(list.includes('域名 {facts.domain}'))
  assert.ok(list.includes('setApplicationDetail(row)'))
  assert.ok(!list.includes('application_control') && !list.includes('lifecycle'))
  const drawer = pool.slice(pool.indexOf('title="应用详情"'), pool.indexOf('title="任务来源"'))
  assert.ok(drawer.includes('显示未采集'))
  assert.ok(drawer.includes('label="域名"') && drawer.includes('label="应用版本"') && drawer.includes('label="基座版本"'))
  assert.ok(drawer.includes('label="生命周期"') && drawer.includes('lifecycleFact'))
  assert.ok(pool.includes('boundLifecycleFact('))
  assert.ok(pool.includes('summary.project === project') && pool.includes('summary.environment === environment') && pool.includes('summary.registration_generation === generation'))
  assert.ok(!drawer.includes('application_control') && !drawer.includes('停用') && !drawer.includes('删除'))
  const page = main.slice(main.indexOf("page === 'applications'"), main.indexOf("page === 'hostops'"))
  const registration = pool.slice(pool.indexOf('async function registerApplication'), pool.indexOf('async function act'))
  assert.ok(registration.includes('applicationRegisterChange(values)'))
  assert.ok(registration.includes('applicationRegisterFailure'))
  assert.ok(registration.includes('状态保持待登记'))
  assert.ok(!registration.includes('application_control') && !registration.includes('lifecycle'))
  const adder = pool.slice(pool.indexOf('title="添加应用"'), pool.indexOf('title="应用详情"'))
  assert.ok(adder.includes('registerApplication'))
  assert.ok(adder.includes('状态保持待登记'))
  assert.ok(!adder.includes('application_control') && !adder.includes('credential') && !adder.includes('enroll'))
  assert.ok(page.includes('域名或版本没有返回时显示未采集'))
  assert.ok(page.includes("api('/api/hostops/v1/agent-pool', {signal})"))
  assert.ok(page.includes('/api/hostops/v1/agent-pool/lifecycle-summary?'))
  assert.ok(page.includes('const showApplications = capabilities?.host_management === true') === false)
})
