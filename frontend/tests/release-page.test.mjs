import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'

const server = await createServer({ server: { middlewareMode: true, hmr: false }, appType: 'custom' })
after(() => server.close())
const { ReleasePage, releaseEvidence, releaseListRows } = await server.ssrLoadModule('/src/OperationsPage.tsx')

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
