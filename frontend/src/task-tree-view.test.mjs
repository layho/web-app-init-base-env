import {test} from 'node:test'
import assert from 'node:assert/strict'
import {defaultWidths,minimumWidths,parseWidths,clampWidth,parseExpanded,versionLabel,compareVersions,candidateKey,taskIdentity} from './task-tree-view.ts'
test('width preferences are bounded and malformed data falls back',()=>{
  assert.deepEqual(parseWidths(null),[...defaultWidths])
  assert.deepEqual(parseWidths([1,2]),[...defaultWidths])
  assert.deepEqual(parseWidths([1,900,NaN,'x',105,155,92]),[minimumWidths[0],800,defaultWidths[2],defaultWidths[3],105,155,92])
  assert.equal(clampWidth(0,240.7),241)
  assert.equal(clampWidth(0,Infinity),defaultWidths[0])
})
test('expansion preferences are deduplicated and validated',()=>{
  assert.deepEqual(parseExpanded(['a','a',null,4,'b','x'.repeat(251)]),['a','b'])
  assert.deepEqual(parseExpanded({}),[])
  assert.equal(parseExpanded(Array.from({length:2100},(_,i)=>String(i))).length,2000)
})
test('only explicit title version labels group tasks',()=>{
  assert.equal(versionLabel('[V0.8.0][W07] work'),'V0.8.0')
  assert.equal(versionLabel(' v0.8.0 later'),'未标注版本')
  assert.equal(versionLabel('[V0.8] incomplete'),'未标注版本')
  assert.deepEqual(['未标注版本','V0.9.0','V0.10.0'].sort(compareVersions),['V0.10.0','V0.9.0','未标注版本'])
})
test('candidate identity requires full head and base; issue and PR keys differ',()=>{
  const a='a'.repeat(40),b='b'.repeat(40)
  assert.equal(candidateKey(a,b),a+':'+b)
  assert.equal(candidateKey(a.slice(0,10),b),null)
  assert.equal(candidateKey(a,null),null)
  assert.notEqual(candidateKey(a,b),candidateKey(a,a))
  assert.equal(taskIdentity({number:1,source:'pr'}),'pr-1')
  assert.equal(taskIdentity({number:1,source:'issue'}),'issue-1')
  assert.equal(taskIdentity({number:1,key:'record-1'}),'record-1')
})

import {visibleTreeExpansion,rowTestState} from './task-tree-view.ts'
test('search expansion permits explicit collapse without changing remembered state',()=>{
  assert.deepEqual(visibleTreeExpansion('PR', ['old'],null,['root'],['root','issue','pr']),['root','issue','pr'])
  assert.deepEqual(visibleTreeExpansion('PR', ['old'],[],['root'],['root','issue','pr']),[])
  assert.deepEqual(visibleTreeExpansion('', ['old'],[],['root'],['root','issue','pr']),['old'])
  assert.deepEqual(visibleTreeExpansion('', null,null,['root'],['root','issue','pr']),['root'])
})
test('missing PR evidence is not inherited from parent task',()=>{
  assert.equal(rowTestState('task','success','failure'),'success')
  assert.equal(rowTestState('pr','success',undefined),null)
  assert.equal(rowTestState('test','failure','success'),'success')
  assert.equal(rowTestState('candidate','success','success'),null)
})

import {mergeVisibleExpansion} from './task-tree-view.ts'
test('filtering and collapsing visible nodes preserves hidden expansion preferences',()=>{
  assert.deepEqual(mergeVisibleExpansion(['root-a','root-b','task-b'],['root-a'],[]),['root-b','task-b'])
  assert.deepEqual(mergeVisibleExpansion(['root-a','root-b'],['root-a'],['root-a']),['root-b','root-a'])
  assert.deepEqual(mergeVisibleExpansion(null,['root-a'],['root-a']),['root-a'])
})
