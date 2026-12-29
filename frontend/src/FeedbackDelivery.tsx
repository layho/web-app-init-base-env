import React from 'react'
import { Alert, Card, Descriptions, Space, Tag, Timeline, Typography } from 'antd'
import { deliveryPhaseText, deliveryPhaseTone } from './delivery-phase'

export type DeliveryStep = { key: string; label: string; state: 'complete' | 'pending' | 'failed' | 'unrecorded'; at: string | null }
export type Delivery = {
  steps: DeliveryStep[]
  current_stage: string
  release_acceptance?: {decision?:string;at?:string;published_at?:string;issue?:number;candidate_sha?:string}
  developer_agent?: string|null
  developer_actor?: string|null
  managed_execution?: {id: number | null; state: string | null} | null
  test_failures?: {number:number; head?:string; phase?:string; at?:string}[]
  submission_diagnostic?: 'verified' | 'awaiting_receipt' | 'awaiting_pr_sync' | 'head_mismatch'
  reported_pr?: number | null
  reported_head?: string | null
  observed_head?: string | null
  executor: { name: string | null; reported_actor?: string | null; mode: string; running: boolean | null; last_run_at: string | null
    next_run_at: string | null; schedule_source: string | null }
  evidence: { issue: number | null; pr: number | null; actions_run?: number | null; related_prs?: Array<{number: number; head_sha?: string | null; test_state?: string | null; merge_state?: string | null}>; head_sha: string | null; merge_sha: string | null }
  last_verified_at: string | null
  stale: boolean
  phase_text?: string | null
}
const failureLabels: Record<string,string> = {'setup-failed':'环境准备失败','fetch-failed':'拉取失败','context-failed':'构建上下文失败','dependencies-failed':'依赖安装失败','pytest-failed':'后端测试失败','compile-failed':'Python 编译失败','frontend-failed':'前端构建失败','test-failed':'容器测试失败','ref-changed':'分支变更'}
function pendingMark(delivery: Delivery, step: DeliveryStep) {
  const managed = delivery.managed_execution?.state
  if (managed === 'completed' && (step.key === 'pr' || step.key === 'tests')) return ' · 本轮执行已结束，等待提交回执'
  if (managed === 'failed') return ' · 执行阻塞'
  return ' · 等待证据'
}
const date = (input: string | null | undefined) => input
  ? new Date(input).toLocaleString('zh-CN', {hour12: false})
  : '尚无可信回执'

export function FeedbackDelivery({delivery, issueBase}: {delivery?: Delivery; issueBase?: string | null}) {
  if (!delivery) return <Alert type="info" showIcon message="旧版反馈尚未生成交付进度快照，请刷新同步" />
  const owner = delivery.developer_agent ?? (delivery.developer_actor ? '账号: '+delivery.developer_actor : '未取得开发负责人信息')
  const pullKind = issueBase?.startsWith('https://github.com/') ? 'pull' : 'pulls'
  const root = (issueBase || '').replace(/\/issues$/, '')
  const issueHref = (number: number) => issueBase ? `${issueBase}/${number}` : undefined
  const pullHref = (number: number) => root ? `${root}/${pullKind}/${number}` : undefined
  const missingHistory = delivery.steps.filter(step => step.state === 'unrecorded').length
  const currentState = deliveryPhaseText(delivery)
  const submissionLabels = {verified: '提交已核验', awaiting_receipt: '等待开发提交回执', awaiting_pr_sync: '已收到提交回执 · 等待 PR 同步', head_mismatch: 'PR HEAD 已变更 · 等待最新交付回执'}
  const diagnostic = delivery.submission_diagnostic
  return <Space direction="vertical" size="middle" style={{width: '100%'}}>
    <Card size="small" title="反馈交付进度" extra={<Tag color={deliveryPhaseTone(delivery.current_stage)} style={{whiteSpace:'normal'}}>{currentState}</Tag>}>
      <Typography.Paragraph type="secondary" style={{marginBottom: 12}}>
        只显示有真实证据的进度。测试、合并、部署和验收分别核实，不能互相代替。
      </Typography.Paragraph>
      {delivery.release_acceptance?.issue && <Alert style={{marginBottom:12}} showIcon type={delivery.release_acceptance.decision==='rejected'?'error':'success'} message={delivery.release_acceptance.decision==='rejected'?'用户验收不通过':'用户验收通过'} description={issueHref(delivery.release_acceptance.issue) ? <a href={issueHref(delivery.release_acceptance.issue)} target="_blank" rel="noreferrer">查看真实验收回执 #{delivery.release_acceptance.issue}</a> : <>验收任务 #{delivery.release_acceptance.issue}</>}/>}
      {delivery.test_failures?.map(f => <Alert key={f.number} type="error" showIcon style={{marginBottom:12}}
        message={`PR #${f.number} · ${failureLabels[f.phase ?? ''] ?? '测试失败'}`}
        description={`HEAD: ${f.head ?? '未记录'}；时间：${date(f.at)}；错误代码：${f.phase ?? '未记录'}。此为当前 PR 的失败证据，不代表旧提交回执已核验。`}/>)}
      {diagnostic && diagnostic !== 'verified' && <Alert showIcon type={diagnostic === 'head_mismatch' ? 'warning' : 'info'}
        message={submissionLabels[diagnostic]}
        description="提交回执、PR 实际 HEAD 必须一致才确认交付；不会借用旧版本测试或部署结果。" style={{marginBottom:12}}/>}
      <Timeline items={delivery.steps.map(step => ({
        color: step.state === 'complete' ? 'green' : step.state === 'failed' ? 'red' : step.state === 'unrecorded' ? 'orange' : 'gray',
        children: <Space direction="vertical" size={0}>
          <Typography.Text strong={step.key === delivery.current_stage}>{step.label}
            {step.state === 'complete' ? ' · 已完成' : step.state === 'failed' ? ' · 失败' : step.state === 'unrecorded' ? ' · 历史回执缺失' : pendingMark(delivery, step)}
          </Typography.Text>
          <Typography.Text type="secondary" style={{fontSize: 12}}>{date(step.at)}</Typography.Text>
        </Space>
      }))}/>
      {missingHistory > 0 && <Alert showIcon type="warning" message={`已有后续进展，但 ${missingHistory} 项历史里程碑缺少独立回执`} description="这些历史阶段没有可信时间记录，不会补造完成时间；当前交付阶段按后续真实 PR、测试回执等证据推进。" />}
      {delivery.stale && <Alert showIcon type="warning" message="进度同步已过期；当前状态可能落后于代码平台" />}
    </Card>
    <Card size="small" title="任务执行与触发">
      <Descriptions size="small" bordered column={1} items={[
        {key:'owner',label:'当前执行负责人',children:owner},
        {key:'actor',label:'最近可信开发回复账号',children:delivery.executor.reported_actor ?? '尚无记录（不等于实际任务执行人）'},
        {key:'mode',label:'执行方式',children:delivery.executor.mode === 'managed_execution'
          ? `Agent Service${delivery.managed_execution?.id ? ' · 执行 #' + delivery.managed_execution.id : ''}`
          : delivery.executor.mode === 'unverified' ? '尚未关联定时任务或实时执行回执' : 'Issue 执行回写（非独立平台心跳）'},
        {key:'running',label:'是否正在执行',children:delivery.executor.running === null ? '未知（没有执行器心跳）'
          : delivery.executor.running ? '有执行回执' : '当前未执行'},
        {key:'previous',label:'最近一次实际执行',children:date(delivery.executor.last_run_at)},
        {key:'next',label:'下一次计划触发',children:date(delivery.executor.next_run_at)},
        {key:'sync',label:'最近同步',children:date(delivery.last_verified_at)}
      ]}/>
      <Alert style={{marginTop:12}} type="info" showIcon
        message="定时任务的计划时间不等于实际开始时间"
        description="未收到可信回执时不会推算触发时间；显示的执行时间若来自 Issue 回写，也不等于独立的调度平台心跳。" />
    </Card>
    <Card size="small" title="交付证据">
      <Space direction="vertical" size="small">
        {delivery.evidence.issue
          ? (issueHref(delivery.evidence.issue)
            ? <a href={issueHref(delivery.evidence.issue)} target="_blank" rel="noopener noreferrer">Issue #{delivery.evidence.issue}</a>
            : <Typography.Text>Issue #{delivery.evidence.issue}</Typography.Text>)
          : <Typography.Text type="secondary">Issue：尚未同步</Typography.Text>}
        {delivery.evidence.pr
          ? (pullHref(delivery.evidence.pr)
            ? <a href={pullHref(delivery.evidence.pr)} target="_blank" rel="noopener noreferrer">修复 PR #{delivery.evidence.pr}</a>
            : <Typography.Text>修复 PR #{delivery.evidence.pr}</Typography.Text>)
          : <Typography.Text type="secondary">修复 PR：尚未核实</Typography.Text>}
        {(delivery.evidence.related_prs ?? []).length > 0 && <Space direction="vertical" size={4}>
          <Typography.Text type="secondary">显式关联的 PR（各自状态独立，不代表全部已部署）</Typography.Text>
          {(delivery.evidence.related_prs ?? []).map(pr => <Space key={pr.number}>
            {pullHref(pr.number)
              ? <a href={pullHref(pr.number)} target="_blank" rel="noopener noreferrer">PR #{pr.number}</a>
              : <Typography.Text>PR #{pr.number}</Typography.Text>}
            <Tag>{pr.test_state ?? '测试未知'}</Tag><Tag>{pr.merge_state ?? '合并未知'}</Tag>
          </Space>)}
        </Space>}
        {diagnostic && diagnostic !== 'verified' && delivery.reported_pr && <Typography.Text>回执 PR：#{delivery.reported_pr}（待核验）</Typography.Text>}
        {diagnostic === 'head_mismatch' && <Space direction="vertical">
          <Typography.Text copyable>回执 HEAD：{delivery.reported_head}</Typography.Text>
          <Typography.Text copyable>观察到的 HEAD：{delivery.observed_head ?? '未记录'}</Typography.Text>
        </Space>}
        {delivery.evidence.head_sha && <Typography.Text copyable>开发 HEAD：{delivery.evidence.head_sha}</Typography.Text>}
        {delivery.evidence.merge_sha && <Typography.Text copyable>合并 SHA：{delivery.evidence.merge_sha}</Typography.Text>}
        {delivery.evidence.actions_run ? <Typography.Text>精确候选 #{delivery.evidence.actions_run}</Typography.Text> : null}
      </Space>
    </Card>
  </Space>
}
