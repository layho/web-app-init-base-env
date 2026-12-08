import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { moduleRows } from './module-nav.mjs'

test('sealed inventory projects only public module fields', () => {
  const view = moduleRows({
    registration: 'sealed',
    modules: [{ id: 'erp', version: '1.0.0', sdk_version: 1, database_role: 'erp_role', secret: 'no' }],
  })
  assert.deepEqual(view, { state: 'ready', rows: [{ id: 'erp', version: '1.0.0', sdk: 1 }] })
  assert.equal(JSON.stringify(view).includes('secret'), false)
  assert.equal(JSON.stringify(view).includes('erp_role'), false)
})

test('an empty sealed registry stays empty and a bad payload stays unknown', () => {
  assert.deepEqual(moduleRows({ registration: 'sealed', modules: [] }), { state: 'empty', rows: [] })
  assert.equal(moduleRows({ registration: 'open', modules: [] }).state, 'unknown')
  assert.equal(moduleRows({ registration: 'sealed', modules: [{ id: 'erp' }] }).state, 'unknown')
  assert.equal(moduleRows(null).state, 'unknown')
})

test('the business-module page does not accept a registration or a secret', async () => {
  const page = await readFile(new URL('./ModuleNav.tsx', import.meta.url), 'utf8')
  const main = await readFile(new URL('./main.tsx', import.meta.url), 'utf8')
  assert.match(main, /api\('\/api\/modules', \{signal\}\)/)
  assert.match(page, /隐藏或展示这一页不授予模块接口权限/)
  assert.equal(page.includes('method:'), false)
  assert.equal(page.includes('<Form'), false)
  assert.equal(page.includes('<Input'), false)
  assert.match(main, /key: 'modules', label: '业务模块'/)
  assert.match(main, /page === 'modules'/)
  assert.match(main, /key: 'modules', label: '业务模块'.*hidden: true/)
  assert.match(main, /key: 'logs', label: '运行诊断'.*hidden: true/)
  const shell = await readFile(new URL('./WorkspaceShell.tsx', import.meta.url), 'utf8')
  assert.match(shell, /label:collapsed\?null:"业务模块"/)
})

test('notification POST loads send the session CSRF token', async () => {
  const source = await readFile(new URL('./NotificationCenter.tsx', import.meta.url), 'utf8')
  assert.match(source, /await call<MessageRow\[\]>\('\/api\/notifications\/query'/)
  assert.match(source, /await call<\{ available: boolean; deliveries: DeliveryRow\[\] \}>\('\/api\/notifications\/deliveries'/)
  assert.doesNotMatch(source, /await api<MessageRow\[\]>\('\/api\/notifications\/query'/)
  assert.doesNotMatch(source, /await api<\{ available: boolean; deliveries: DeliveryRow\[\] \}>\('\/api\/notifications\/deliveries'/)
})
