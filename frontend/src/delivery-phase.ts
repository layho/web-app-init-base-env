export type DeliveryPhaseStep = { key: string; label: string; state?: string | null }

export type DeliveryPhaseInput = {
  phase_text?: string | null
  current_stage?: string | null
  steps?: DeliveryPhaseStep[] | null
}

// Same words as app/feedback_delivery.chain_surface. An explicit phase_text
// from the API wins; this fallback covers payloads that only have the timeline.
export function deliveryPhaseText(delivery?: DeliveryPhaseInput | null): string {
  const explicit = typeof delivery?.phase_text === 'string' ? delivery.phase_text.trim() : ''
  if (explicit) return explicit
  const stage = delivery?.current_stage
  const steps = delivery?.steps ?? []
  if (stage === 'blocked') return '需处理阻塞'
  if (stage === 'rejected' || steps.some(step => step.key === 'accepted' && step.state === 'failed')) return '验收不通过 · 待修复'
  if (steps.some(step => step.key === 'deployed' && step.state === 'failed')) return '部署失败'
  if (steps.some(step => step.key === 'tests' && step.state === 'failed') || stage === 'failed') {
    return steps.some(step => step.key === 'tests' && step.state === 'failed') ? '测试失败 · 等待修复' : '测试或部署失败'
  }
  if (stage === 'complete') return '交付链路已完成'
  return steps.find(step => step.key === stage)?.label ?? '等待交付证据'
}

export function deliveryPhaseTone(stage?: string | null): 'error' | 'success' | 'processing' {
  if (stage === 'blocked' || stage === 'failed' || stage === 'rejected') return 'error'
  if (stage === 'complete') return 'success'
  return 'processing'
}
