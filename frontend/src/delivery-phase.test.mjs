import {test} from 'node:test'
import assert from 'node:assert/strict'
import {deliveryPhaseText, deliveryPhaseTone} from './delivery-phase.ts'

test('explicit chain text wins over a stale waiting label', () => {
  assert.equal(deliveryPhaseText({
    phase_text: '测试失败 · 等待修复',
    current_stage: 'pr',
    steps: [{key: 'pr', label: '提交修复 PR', state: 'complete'}],
  }), '测试失败 · 等待修复')
})

test('failed and rejected stages are not shown as waiting for evidence', () => {
  assert.equal(deliveryPhaseText({
    current_stage: 'failed',
    steps: [{key: 'tests', label: 'Gitea Actions 测试', state: 'failed'}, {key: 'pr', label: '提交修复 PR', state: 'complete'}],
  }), '测试失败 · 等待修复')
  assert.equal(deliveryPhaseText({
    current_stage: 'failed',
    steps: [{key: 'deployed', label: '部署验证', state: 'failed'}],
  }), '部署失败')
  assert.equal(deliveryPhaseText({current_stage: 'rejected', steps: []}), '验收不通过 · 待修复')
  assert.equal(deliveryPhaseText({current_stage: 'blocked', steps: []}), '需处理阻塞')
  assert.equal(deliveryPhaseText({current_stage: 'complete', steps: []}), '交付链路已完成')
  assert.equal(deliveryPhaseText({current_stage: 'coding', steps: [{key: 'coding', label: '开始开发', state: 'pending'}]}), '开始开发')
  assert.equal(deliveryPhaseText(null), '等待交付证据')
})

test('terminal chain stages use a distinct tone', () => {
  assert.equal(deliveryPhaseTone('failed'), 'error')
  assert.equal(deliveryPhaseTone('rejected'), 'error')
  assert.equal(deliveryPhaseTone('blocked'), 'error')
  assert.equal(deliveryPhaseTone('complete'), 'success')
  assert.equal(deliveryPhaseTone('published'), 'processing')
  assert.equal(deliveryPhaseTone(null), 'processing')
})
