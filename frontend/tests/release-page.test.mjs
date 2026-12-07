import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'

const server = await createServer({ server: { middlewareMode: true, hmr: false }, appType: 'custom' })
after(() => server.close())
const { ReleasePage, acceptanceConfirmationError, acceptanceFeatures, releaseEvidence, releaseListRows } = await server.ssrLoadModule('/src/OperationsPage.tsx')

function renderGate(state, reason, releaseVersion = '0.1.18') {
  return renderToStaticMarkup(createElement(ReleasePage, {
    data: {
      version: '0.1.18', running_sha: 'a'.repeat(40), deployments: [],
      releases: [{ version: releaseVersion, title: '候选', acceptance_required: true }],
      acceptance: { enabled: true, ready: false, state, reason },
    }, loading: false,
  }))
}

for (const [reason, version] of [
  ['preview 已更新，当前页面仍是旧版', '0.1.18'],
  ['部署请求尚未完成', '0.1.18'],
  ['运行版本与最新版本记录不一致', '0.1.19'],
]) {
  test(reason, () => {
    const html = renderGate('not_requested', reason, version)
    assert.ok(html.includes('当前页面暂不可验收'))
    assert.ok(html.includes(reason))
    const buttons = html.match(/<button\b[^>]*>(?:(?!<\/button>)[\s\S])*?<\/button>/g) ?? []
    const accept = buttons.filter(button => button.includes('验收通过'))
    assert.ok(accept.length > 0)
    assert.ok(accept.every(button => /<button\b[^>]*\bdisabled(?:=""|\s|>)/.test(button)))
  })
}

test('已发布的旧提交同时显示新候选提示', () => {
  const html = renderGate('published', 'preview 已更新，当前页面仍是旧版')
  assert.ok(html.includes('验收通过 · 已发布 main'))
  assert.ok(html.includes('当前页面暂不可验收'))
  assert.ok(html.includes('preview 已更新，当前页面仍是旧版'))
})


test('version evidence never infers main or a successful deployment from running SHA',()=>{
  const a='a'.repeat(40), b='b'.repeat(40)
  const evidence=releaseEvidence({version:'0.1.40',running_sha:a,releases:[],acceptance:{enabled:true,state:'published',preview_sha:b},deployments:[{code:'update_restart_failed',sha:b,at:'2026-11-25T00:00:00Z'}]})
  assert.equal(evidence.running,a)
  assert.equal(evidence.preview,b)
  assert.equal(evidence.main,'未记录')
  assert.equal(evidence.deployedSha,'未记录')
})
test('deployment evidence uses latest actual successful event',()=>{
  const a='a'.repeat(40), b='b'.repeat(40)
  const evidence=releaseEvidence({running_sha:a,deployments:[{code:'update_ok',sha:a,at:'2026-11-24T00:00:00Z'},{code:'install_ok',sha:b,at:'2026-11-25T00:00:00Z'}]})
  assert.equal(evidence.deployedSha,b)
})


test('published but unaccepted version displays real main and no candidate rejection',()=>{
  const sha='a'.repeat(40)
  const html=renderToStaticMarkup(createElement(ReleasePage,{data:{version:'0.2.0',running_sha:sha,releases:[{version:'0.2.0',title:'正式版',acceptance_required:true}],deployments:[],acceptance:{enabled:true,state:'not_requested',ready:true,is_published:true,main_sha:sha,preview_sha:sha}},loading:false}))
  assert.ok(html.includes('已发布 · 待补验收'))
  assert.equal(html.includes('验收不通过'),false)
  assert.equal(releaseEvidence({acceptance:{main_sha:sha}}).main,sha)
})


test('same version deployments remain distinct by exact SHA without invented historical version metadata',()=>{
  const a='a'.repeat(40),b='b'.repeat(40),c='c'.repeat(40)
  const rows=releaseListRows({version:'0.6.0',running_sha:a,releases:[{version:'0.6.0',title:'当前更新',changes:[]}],acceptance:{enabled:true,state:'not_requested',preview_sha:c,main_sha:b},deployments:[{code:'update_ok',sha:a,at:'2026-12-01T02:00:00Z'},{code:'update_ok',sha:b,at:'2026-12-01T01:00:00Z'},{code:'update_ok',sha:b,at:'2026-12-01T00:00:00Z'}]})
  assert.equal(rows[0].sha,a)
  assert.equal(rows[0].current,true)
  assert.equal(rows[0].version,'0.6.0')
  assert.equal(rows.filter(row=>row.sha===b).length,1)
  assert.equal(rows.find(row=>row.sha===b).version,undefined)
  assert.equal(rows.find(row=>row.sha===c).state,'candidate')
})

test('only running candidate row offers acceptance controls',()=>{
  const a='a'.repeat(40),b='b'.repeat(40)
  const html=renderToStaticMarkup(createElement(ReleasePage,{data:{version:'0.6.0',running_sha:a,releases:[{version:'0.6.0',title:'当前更新',acceptance_required:true,changes:[]},{version:'0.5.0',title:'历史更新',acceptance_required:true,changes:[]}],deployments:[{code:'update_ok',sha:a,at:'2026-12-01T02:00:00Z'},{code:'update_ok',sha:b,at:'2026-12-01T01:00:00Z'}],acceptance:{enabled:true,state:'not_requested',ready:true,is_published:false,preview_sha:a,main_sha:b}},loading:false}))
  const buttons=html.match(/<button\b[^>]*>(?:(?!<\/button>)[\s\S])*?<\/button>/g)??[]
  assert.equal(buttons.filter(b=>b.includes('验收通过')).length,1)
  assert.equal(buttons.filter(b=>b.includes('验收不通过')).length,1)
  assert.ok(html.includes('版本与部署列表'))
})

function candidatePage(extra = {}, deployments = []) {
  const running = 'a'.repeat(40)
  const main = 'b'.repeat(40)
  return {
    version: '0.8.0', running_sha: running,
    releases: [{version: '0.8.0', title: '候选', acceptance_required: true, changes: []}],
    deployments: deployments.length ? deployments : [{code: 'update_ok', sha: running, at: '2026-12-06T00:00:00Z'}],
    acceptance: {
      enabled: true, state: 'not_requested', ready: true, is_published: false,
      main_sha: main, preview_sha: running,
      features: [{pr: 445, title: '累计验收功能聚合'}], features_unavailable: false,
      ...extra,
    },
  }
}

test('acceptance page shows the cumulative feature list and its pull request', () => {
  const html = renderToStaticMarkup(createElement(ReleasePage, {data: candidatePage(), loading: false}))
  assert.match(html, /自 Main 起的累计功能/)
  assert.match(html, /href="https:\/\/github.com\/layho\/web-app-init-base-env\/pull\/445"/)
  assert.match(html, /累计验收功能聚合/)
  assert.match(html, /尚未部署的更新 Preview 不计入/)
  assert.doesNotMatch(html, /没有待发布的累计功能/)
})

test('unavailable feature list is not presented as an empty release', () => {
  const html = renderToStaticMarkup(createElement(ReleasePage, {
    data: candidatePage({features: [], features_unavailable: true}), loading: false,
  }))
  assert.match(html, /累计功能清单暂时无法取得/)
  assert.doesNotMatch(html, /没有待发布的累计功能/)
  assert.doesNotMatch(html, /对比未列出可展示的变更/)
})

test('feature titles are text and only integer pull requests become links', () => {
  const hostile = '<img src=x onerror=alert(1)>'
  const data = candidatePage({features: [
    {pr: '445', title: hostile},
    {pr: -1, title: 'negative'},
    {pr: 1.5, title: 'fraction'},
    {pr: null, title: 'direct commit'},
  ]})
  const html = renderToStaticMarkup(createElement(ReleasePage, {data, loading: false}))
  assert.match(html, /&lt;img src=x onerror=alert\(1\)&gt;/)
  assert.doesNotMatch(html, /<img src=x/)
  assert.doesNotMatch(html, /pull\/445|pull\/-1|pull\/1\.5/)
  assert.match(html, /未关联 PR/)
  assert.match(html, /direct commit/)
  assert.equal(acceptanceFeatures(data).items.every(item => item.pr === null), true)
})

test('feature marks separate gitea pulls, historical github pulls and deferred imports', () => {
  const data = candidatePage({features: [
    {pr: 12, title: 'old squash (#12)', source: 'github', url: 'https://github.com/layho/web-app-init-base-env/pull/12'},
    {pr: 49, title: 'current gitea', source: 'gitea', url: 'http://127.0.0.1:3000/layho/web-app-init-base-env/pulls/49'},
    {pr: 7, title: 'unsafe gitea url', source: 'gitea', url: 'https://evil.example/pulls/7'},
    {pr: null, title: '暂缓导入', source: 'legacy_import'},
    {pr: null, title: 'plain commit', source: 'unlinked'},
  ]})
  const html = renderToStaticMarkup(createElement(ReleasePage, {data, loading: false}))
  assert.match(html, /历史 GitHub PR #12/)
  assert.match(html, /href="http:\/\/127\.0\.0\.1:3000\/layho\/web-app-init-base-env\/pulls\/49"/)
  assert.match(html, />PR #49</)
  assert.doesNotMatch(html, /evil\.example/)
  assert.match(html, /历史暂缓导入/)
  assert.match(html, /未关联 PR/)
  assert.match(html, /plain commit/)
})

test('carried acceptance offers a fresh decision and does not keep the old issue', () => {
  const html = renderToStaticMarkup(createElement(ReleasePage, {
    data: candidatePage({baseline_carried: true}), loading: false,
  }))
  assert.match(html, /先前验收已因发布基线变化结转/)
  assert.doesNotMatch(html, /查看验收或修复任务/)
  const buttons = html.match(/<button\b[^>]*>(?:(?!<\/button>)[\s\S])*?<\/button>/g) ?? []
  const accept = buttons.filter(button => button.includes('验收通过') && !button.includes('disabled'))
  assert.equal(accept.length, 1)
})

test('published main shows no pending cumulative features', () => {
  const sha = 'c'.repeat(40)
  const html = renderToStaticMarkup(createElement(ReleasePage, {data: {
    version: '0.8.0', running_sha: sha,
    releases: [{version: '0.8.0', title: '正式版', acceptance_required: true}],
    deployments: [{code: 'update_ok', sha, at: '2026-12-06T00:00:00Z'}],
    acceptance: {enabled: true, state: 'not_requested', ready: true, is_published: true, main_sha: sha, preview_sha: sha, features: [], features_unavailable: false},
  }, loading: false}))
  assert.match(html, /没有待发布的累计功能/)
  assert.match(html, /已发布 · 待补验收/)
})

test('failed recovery stays on its own row and does not become the published version', () => {
  const running = 'a'.repeat(40)
  const failed = 'd'.repeat(40)
  const rows = releaseListRows(candidatePage({}, [
    {code: 'update_ok', sha: running, at: '2026-12-06T02:00:00Z'},
    {code: 'rollback_failed', sha: failed, at: '2026-12-06T01:00:00Z', detail: 'health'},
    {code: 'update_test_build_failed', sha: failed, at: '2026-12-05T01:00:00Z'},
  ]))
  assert.equal(rows.find(row => row.sha === failed).state, 'failed')
  assert.equal(rows.find(row => row.sha === running).current, true)
  const html = renderToStaticMarkup(createElement(ReleasePage, {data: candidatePage({}, [
    {code: 'update_ok', sha: running, at: '2026-12-06T02:00:00Z'},
    {code: 'rollback_failed', sha: failed, at: '2026-12-06T01:00:00Z', detail: 'health'},
  ]), loading: false}))
  assert.match(html, /部署失败/)
  assert.match(html, new RegExp(failed.slice(0, 10)))
})

test('confirmation refuses a candidate that drifted after the dialog opened', () => {
  const current = candidatePage()
  const opened = {sha: current.running_sha, version: current.version}
  assert.equal(acceptanceConfirmationError(opened, current, true), null)
  const moved = {...current, running_sha: 'c'.repeat(40)}
  assert.equal(acceptanceConfirmationError(opened, moved, true), '运行版本或候选状态已变化，请刷新后重新验收')
  assert.equal(acceptanceConfirmationError(opened, {...current, version: '0.8.1'}, true), '运行版本或候选状态已变化，请刷新后重新验收')
  assert.equal(acceptanceConfirmationError(opened, current, false), '运行版本或候选状态已变化，请刷新后重新验收')
})

test('historical MacCI success explains retesting without overriding a current result', async()=>{
  const {historicalPassLabel}=await server.ssrLoadModule('/src/macciReceiptView.ts')
  const previous={base:'a'.repeat(40),merge:'b'.repeat(40),finished_at:'2026-12-03T07:41:24Z',reason:'base_changed'}
  assert.equal(historicalPassLabel(previous,'unknown',false),'旧基线曾通过 · 基线变化 · 待重新测试')
  assert.equal(historicalPassLabel(previous,'pending',false),'旧基线曾通过 · 基线变化 · 重新测试中')
  assert.equal(historicalPassLabel({...previous,reason:'candidate_changed'},'unknown',false),'旧候选曾通过 · 候选变化 · 待重新测试')
  assert.equal(historicalPassLabel(previous,'unknown',true),null)
  assert.equal(historicalPassLabel(previous,'success',false),null)
  assert.equal(historicalPassLabel(previous,'failure',false),null)
  assert.equal(historicalPassLabel(null,'unknown',false),null)
})
