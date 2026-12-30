export const NOT_COLLECTED = '未采集'

export type ApplicationRow = {
  project: string
  repository: string
  environment: string
  enrolled: number
  suspended?: number
  domain?: string | null
  app_version?: string | null
  foundation_version?: string | null
  running_sha?: string | null
  current_task?: string | null
  observed_at?: string | null
}

export type GrantRow = { project: string; environment: string; agent: string }

export type ApplicationStatus = 'suspended' | 'pending' | 'enrolled'

export function collected(value: unknown) {
  return typeof value === 'string' && value.trim() ? value.trim() : NOT_COLLECTED
}

export function applicationStatus(row: ApplicationRow): ApplicationStatus {
  if (row.suspended) return 'suspended'
  if (row.enrolled) return 'enrolled'
  return 'pending'
}

export function applicationStatusLabel(status: ApplicationStatus) {
  if (status === 'suspended') return '已停用'
  if (status === 'enrolled') return '已登记'
  return '待登记'
}

export function applicationAuthorizationStats(rows: readonly ApplicationRow[]) {
  const counts = {total: rows.length, enrolled: 0, pending: 0, suspended: 0, online: null as number | null}
  for (const row of rows) {
    const status = applicationStatus(row)
    if (status === 'enrolled') counts.enrolled += 1
    else if (status === 'suspended') counts.suspended += 1
    else counts.pending += 1
  }
  // The authorization list never carries an online observation, so online stays uncollected.
  return counts
}

export function applicationAgents(row: ApplicationRow, grants: readonly GrantRow[]) {
  return grants
    .filter(grant => grant.project === row.project && grant.environment === row.environment)
    .map(grant => grant.agent)
}

export function filterApplications<T extends ApplicationRow>(
  rows: readonly T[],
  grants: readonly GrantRow[],
  query: string,
  status: 'all' | ApplicationStatus,
) {
  const needle = query.trim().toLowerCase()
  return rows.filter(row => {
    if (status !== 'all' && applicationStatus(row) !== status) return false
    if (!needle) return true
    const haystack = [row.project, row.repository, row.environment, ...applicationAgents(row, grants)]
      .join('\n')
      .toLowerCase()
    return haystack.includes(needle)
  })
}

export function applicationRegisterChange(input: {project: string; environment: string; repository: string}) {
  return {
    action: 'application' as const,
    values: {
      project: input.project.trim(),
      environment: input.environment,
      repository: input.repository.trim(),
    },
  }
}

export function applicationRegisterFailure(message: unknown) {
  return typeof message === 'string' && message.trim() ? message.trim() : '登记没有完成。请核对应用标识、环境和仓库。'
}

export function lifecycleSummaryFact(summary: {code?: string; state?: string} | null, message = '') {
  if (message === 'stale_generation') return '旧代次'
  if (message === 'invalid credential' || message === 'credential is out of scope' || message === 'Login required' || message === '当前实例没有宿主管理权限' || message === 'Agent 服务拒绝了当前实例的授权' || message === '当前实例未配置 Agent 服务权限') return '无权限'
  if (summary?.code === 'ok' && typeof summary.state === 'string' && summary.state.trim()) return summary.state.trim()
  return '无记录'
}

export type LifecycleFactBinding = {
  project: string
  environment: string
  generation: number
  fact: string
}

export function boundLifecycleFact(
  current: {project: string; environment: string; generation: number} | null,
  stored: LifecycleFactBinding | null,
) {
  if (!current || !stored) return '无记录'
  if (stored.project !== current.project || stored.environment !== current.environment || stored.generation !== current.generation) return '无记录'
  return stored.fact
}

export function applicationDetailFacts(row: ApplicationRow, grants: readonly GrantRow[]) {
  return {
    project: row.project,
    repository: row.repository,
    environment: row.environment,
    domain: collected(row.domain),
    appVersion: collected(row.app_version),
    foundationVersion: collected(row.foundation_version),
    runningSha: collected(row.running_sha),
    currentTask: collected(row.current_task),
    observedAt: collected(row.observed_at),
    status: applicationStatusLabel(applicationStatus(row)),
    scheduling: row.suspended ? '已停用' : '启用',
    enrolled: row.enrolled ? '已登记' : '待登记',
    agents: applicationAgents(row, grants),
  }
}
