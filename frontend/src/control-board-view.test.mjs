import {test} from 'node:test'
import assert from 'node:assert/strict'
import {boardRows, emptyBecauseNoRows, enabledActions, failureRows, historyRows} from './controlBoardView.ts'
import {workspaceTheme, getWorkspaceTheme} from './workspace-theme.ts'
import {receiptPresentation} from './macciReceiptView.ts'

test('an unconfigured board has no invented rows', () => {
  const body = {state: 'not_configured', items: [], history: [], failures: [], tests: [], actions: []}
  assert.equal(emptyBecauseNoRows(body), true)
  assert.deepEqual(boardRows(body), [])
  assert.deepEqual(enabledActions(body), [])
})

test('rows keep the owner, time, and authority returned by the server', () => {
  const body = {
    state: 'available',
    items: [{
      task_id: 'tsk_w01',
      owner: {display: 'alice', evidence: 'recorded'},
      recorded_at: '2026-11-28T01:00:00Z',
      tests: [{task_id: 'tsk_w01', state: 'recorded', authoritative: false}],
      failure_reasons: [],
      advisory_failures: [{display: '日志失败', authoritative: false}],
      history: [{event_id: 'evt_task', occurred_at: '2026-11-28T01:00:00Z', state: 'PENDING', authoritative: false}],
    }],
    history: [{event_id: 'evt_task', occurred_at: '2026-11-28T01:00:00Z', state: 'PENDING', authoritative: false}],
    failures: [{display: '日志失败', authoritative: false, at: '2026-11-28T01:02:00Z'}],
    actions: [
      {id: 'unblock', enabled: true, calls_authority: true, connected_executor: true, task_id: 'tsk_w01'},
      {id: 'merge', enabled: false, calls_authority: true, code: 'NOT_AUTHORIZED'},
    ],
  }
  assert.deepEqual(boardRows(body), [{
    task_id: 'tsk_w01',
    owner: 'alice',
    owner_evidence: 'recorded',
    at: '2026-11-28T01:00:00Z',
    tests: 1,
    failures: 1,
  }])
  assert.equal(historyRows(body)[0].authoritative, false)
  assert.equal(failureRows(body)[0].text, '日志失败')
  assert.deepEqual(enabledActions(body).map(item => item.id), ['unblock'])
  assert.equal(emptyBecauseNoRows(body), false)
})

test('the shared shell uses frozen Soft UI tokens across both themes', () => {
  assert.equal(workspaceTheme.algorithm, 'dark')
  const dark = getWorkspaceTheme('dark')
  const light = getWorkspaceTheme('light')
  assert.equal(dark.headerHeight, 68)
  assert.equal(light.headerHeight, 68)
  assert.equal(dark.token.colorBgLayout, '#202226')
  assert.equal(light.token.colorBgLayout, '#e9eaec')
  assert.equal(dark.token.colorBgContainer, '#2d3036')
  assert.equal(light.token.colorBgContainer, '#f3f4f5')
  assert.equal(dark.components.Layout.headerBg, '#272a30')
  assert.equal(light.components.Layout.headerBg, '#eef0f2')
  assert.equal(light.token.colorPrimary, '#3567b5')
  assert.equal(dark.token.colorPrimary, '#99b9fa')
  assert.equal(light.token.borderRadius, 10)
  assert.equal(dark.components.Card.borderRadiusLG, 17)
  assert.notEqual(dark.token.colorText, light.token.colorText)
})


test('receipt display never promotes stale, untrusted or legacy success signals', () => {
  const good = {source:'github_raw_statuses', at:'2026-11-28T01:00:00Z', reason:null, matches:true}
  assert.equal(receiptPresentation(good,false).matched,true)
  assert.equal(receiptPresentation(good,true).matched,false)
  assert.equal(receiptPresentation(undefined,false).matched,false)
  for (const [reason,label] of [
    ['test_receipt_creator_missing','回执身份缺失'],
    ['test_receipt_creator_untrusted','回执身份不可信'],
    ['test_receipt_candidate_mismatch','回执与当前候选不一致'],
    ['test_receipt_missing','缺少 Gitea Actions 回执'],
    ['test_status_request_failed','回执请求失败'],
  ]) {
    const result = receiptPresentation({...good, reason, matches:false},false)
    assert.equal(result.matched,false)
    assert.equal(result.label,label)
    assert.ok(result.hint.length>0)
  }
  assert.equal(receiptPresentation({...good,source:'untrusted'},false).matched,false)
  assert.equal(receiptPresentation({...good,reason:'__proto__'},false).matched,false)
})
