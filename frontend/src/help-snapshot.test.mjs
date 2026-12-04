import {test} from 'node:test'
import assert from 'node:assert/strict'
import {readVersionBoundGuide} from './help-snapshot.ts'
const current={version:'0.8.0',running_sha:'a'.repeat(40)}
test('guide is bound to two matching version observations',async()=>{
  const calls=[];const guide={title:'current guide'}
  const result=await readVersionBoundGuide(async()=>{calls.push('version');return current},async()=>{calls.push('guide');return guide})
  assert.deepEqual(calls,['version','guide','version']);assert.deepEqual(result,{identity:current,guide})
})
test('unknown SHA prevents fetching unverified guide',async()=>{
  await assert.rejects(readVersionBoundGuide(async()=>({...current,running_sha:'unknown'}),async()=>{assert.fail('guide must not be read')}),/尚未核实/)
})
test('deployment during guide read is rejected',async()=>{
  let calls=0
  await assert.rejects(readVersionBoundGuide(async()=>++calls===1?current:{...current,running_sha:'b'.repeat(40)},async()=>({title:'old'})),/发生变化/)
})
test('network failure or missing guide cannot reuse cache',async()=>{
  await assert.rejects(readVersionBoundGuide(async()=>current,async()=>{throw new Error('offline')}),/offline/)
  await assert.rejects(readVersionBoundGuide(async()=>current,async()=>undefined),/未返回帮助内容/)
})
