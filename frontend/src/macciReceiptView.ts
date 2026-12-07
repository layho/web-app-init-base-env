export type ReceiptDiagnostic = {
  source: string; at: string | null; reason: string | null; matches: boolean
}

const guidance: Record<string, [string, string]> = {
  test_receipt_missing: ['缺少 Gitea Actions 回执', '先同步当前 PR；没有回执时检查 Gitea Actions 运行器与测试队列。'],
  test_receipt_creator_missing: ['回执身份缺失', '核对 Gitea 原始 statuses 接口与 CI 凭据，不要使用缺少身份的成功信号。'],
  test_receipt_creator_untrusted: ['回执身份不可信', '核对 CI 凭据归属，使用可信身份重新测试。'],
  test_receipt_not_success: ['最新 Gitea Actions 回执未通过', '查看最新测试阶段或失败报告，修复后重新测试。'],
  test_candidate_invalid: ['候选 SHA 尚未确定', '刷新 PR，核对当前目标基线与合并候选。'],
  test_receipt_candidate_mismatch: ['回执与当前候选不一致', '刷新目标分支，针对当前 HEAD/base/merge 重新测试。'],
  test_status_response_invalid: ['回执响应不可核实', '检查同步状态及 代码平台 API，再刷新。'],
  test_status_request_failed: ['回执请求失败', '检查同步状态、网络和 API 凭据，再刷新。'],
}

const giteaGuidance: Record<string, [string, string]> = {
  test_receipt_missing: ['缺少精确候选回执', '先同步当前 PR；没有回执时检查 Gitea Actions 的 exact-candidate 作业。'],
  test_receipt_creator_untrusted: ['回执身份不可信', '核对精确候选回执的创建者，使用可信身份重新测试。'],
  test_receipt_not_success: ['最新精确候选回执未通过', '查看 Gitea Actions 的 exact-candidate 作业，修复后重新测试。'],
  test_candidate_invalid: ['候选 SHA 尚未确定', '刷新 PR，核对当前目标基线与合并候选。'],
  test_receipt_candidate_mismatch: ['回执与当前候选不一致', '刷新目标分支，针对当前 head、base、merge、tree 重新测试。'],
  test_status_response_invalid: ['回执响应不可核实', '检查 Gitea 状态接口，再刷新。'],
  test_status_request_failed: ['回执请求失败', '检查同步状态、网络和 Gitea 凭据，再刷新。'],
}

export function receiptPresentation(diagnostic: ReceiptDiagnostic | undefined, stale: boolean) {
  if (stale) return {matched: false, label: '回执同步已过期', hint: '请先立即同步；旧记录不能确认当前候选。'}
  if (diagnostic?.source === 'gitea_exact_candidate' && diagnostic.matches === true && diagnostic.reason === null)
    return {matched: true, label: '精确候选回执匹配', hint: '最新 Gitea Actions 回执的 base 与 merge 匹配当前候选。发布前仍由验收接口核对 head 与 tree。'}
  if (diagnostic?.source === 'github_raw_statuses' && diagnostic.matches === true && diagnostic.reason === null)
    return {matched: true, label: '回执字段匹配', hint: '最新原始状态的身份、基线和候选匹配；不代表其他合并或发布门禁已满足。'}
  const table = diagnostic?.source === 'gitea_exact_candidate' ? giteaGuidance : diagnostic?.source === 'github_raw_statuses' ? guidance : null
  const reason = table ? diagnostic?.reason : null
  const fallback = diagnostic?.source === 'gitea_exact_candidate'
    ? ['可信回执待核实', '请立即同步当前 PR，核对最新 Gitea Actions 精确候选回执。']
    : ['可信回执待核实', '请立即同步当前 PR，核对最新 Gitea Actions 原始回执。']
  const [label, hint] = reason && table && Object.prototype.hasOwnProperty.call(table, reason) ? table[reason] : fallback
  return {matched: false, label, hint}
}

export type PreviousPass = {base:string; merge:string; finished_at:string; reason:'base_changed'|'candidate_changed'}

export function historicalPassLabel(previous: PreviousPass | null | undefined, state: string, stale: boolean): string | null {
  if (!previous || stale || !['unknown','pending'].includes(state)) return null
  const reason = previous.reason==='base_changed'?'旧基线曾通过 · 基线变化':'旧候选曾通过 · 候选变化'
  return reason+' · '+(state==='pending'?'重新测试中':'待重新测试')
}
