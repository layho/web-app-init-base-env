export type ReceiptDiagnostic = {
  source: string; at: string | null; reason: string | null; matches: boolean
}

const guidance: Record<string, [string, string]> = {
  test_receipt_missing: ['缺少 MacCI 回执', '先同步当前 PR；没有回执时检查 MacCI 服务和测试队列。'],
  test_receipt_creator_missing: ['回执身份缺失', '核对 GitHub 原始 statuses 接口及 MacCI 凭据，不要使用缺少身份的成功信号。'],
  test_receipt_creator_untrusted: ['回执身份不可信', '核对 MacCI 凭据归属，使用可信身份重新测试。'],
  test_receipt_not_success: ['最新 MacCI 回执未通过', '查看最新测试阶段或失败报告，修复后重新测试。'],
  test_candidate_invalid: ['候选 SHA 尚未确定', '刷新 PR，核对当前目标基线与合并候选。'],
  test_receipt_candidate_mismatch: ['回执与当前候选不一致', '刷新目标分支，针对当前 HEAD/base/merge 重新测试。'],
  test_status_response_invalid: ['回执响应不可核实', '检查同步状态及 GitHub API，再刷新。'],
  test_status_request_failed: ['回执请求失败', '检查同步状态、网络和 API 凭据，再刷新。'],
}

export function receiptPresentation(diagnostic: ReceiptDiagnostic | undefined, stale: boolean) {
  if (stale) return {matched: false, label: '回执同步已过期', hint: '请先立即同步；旧记录不能确认当前候选。'}
  if (diagnostic?.source === 'github_raw_statuses' && diagnostic.matches === true && diagnostic.reason === null)
    return {matched: true, label: '回执字段匹配', hint: '最新原始状态的身份、基线和候选匹配；不代表其他合并或发布门禁已满足。'}
  const reason = diagnostic?.source === 'github_raw_statuses' ? diagnostic.reason : null
  const [label, hint] = reason && Object.prototype.hasOwnProperty.call(guidance, reason) ? guidance[reason] : ['可信回执待核实', '请立即同步当前 PR，核对最新 MacCI 原始回执。']
  return {matched: false, label, hint}
}

export type PreviousPass = {base:string; merge:string; finished_at:string; reason:'base_changed'|'candidate_changed'}

export function historicalPassLabel(previous: PreviousPass | null | undefined, state: string, stale: boolean): string | null {
  if (!previous || stale || !['unknown','pending'].includes(state)) return null
  const reason = previous.reason==='base_changed'?'旧基线曾通过 · 基线变化':'旧候选曾通过 · 候选变化'
  return reason+' · '+(state==='pending'?'重新测试中':'待重新测试')
}
