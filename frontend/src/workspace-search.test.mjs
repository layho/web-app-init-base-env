import {test} from 'node:test'
import assert from 'node:assert/strict'
import {workspaceSearch} from './workspace-search.ts'
const pages=[{key:'tasks',label:'开发任务'},{key:'settings',label:'系统设置'}]
const tasks=[{number:31,title:'Agent 调度',owner:'Codex',pr_numbers:[78]},{number:31,source:'pr',title:'独立代码'},{number:312,title:'不匹配编号'},{number:31,title:'重复任务'}]
test('empty search shows only permitted pages',()=>{
  assert.deepEqual(workspaceSearch('',pages,tasks).map(x=>x.key),['tasks','settings'])
  assert.deepEqual(workspaceSearch('宿主',pages,tasks),[])
})
test('exact number distinguishes Issue and PR and does not match a prefix',()=>{
  assert.deepEqual(workspaceSearch('＃３１',pages,tasks).map(x=>x.key),['issue-31','pr-31'])
  assert.deepEqual(workspaceSearch('#78',pages,tasks).map(x=>x.key),['issue-31'])
  assert.deepEqual(workspaceSearch('3',pages,tasks),[])
})
test('multiterm search, deduplication and bounded results',()=>{
  assert.deepEqual(workspaceSearch('agent CODEX',pages,tasks).map(x=>x.key),['issue-31'])
  assert.equal(workspaceSearch('任务',pages,tasks)[0].key,'tasks')
  assert.equal(workspaceSearch('sample',[],Array.from({length:20},(_,i)=>({number:i,title:'sample'}))).length,12)
})
