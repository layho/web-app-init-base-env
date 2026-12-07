export type SessionRow = {
  execution: number | null
  task: string
  state: string
  outcome: string
  agent: string
  session: string
  checkpoint: string
  summary: string
  checkpoints: number | null
}
export function sessionPage(payload: {available?: boolean; sessions?: unknown} | null | undefined, page?: number): {
  state: 'unavailable' | 'unknown' | 'empty' | 'ready'
  rows: SessionRow[]
  page: number
  pages: number
}
export type TakeoverMessage = {
  role: string
  kind: string
  summary: string
  eventId: string
  head: string
  pull: string
  receipt: string
}
export type TakeoverCheckpoint = {
  at: string
  stage: string
  summary: string
  head: string
  workspace: string
  next_action: string
  external_wait: string
  side_effects: string
  acceptance: string
}
export function takeoverView(body: unknown): {
  state: 'unknown' | 'ready'
  fields: {key: string; value: string}[]
  messages: TakeoverMessage[]
  checkpoints: TakeoverCheckpoint[]
}
export type SubscriptionRow = {
  event: string
  enabled: boolean | null
  quietStart: number | null
  quietEnd: number | null
  digest: boolean | null
}
export function quietWindow(start: number | null, end: number | null): string
export function subscriptionRows(payload: {available?: boolean; subscriptions?: unknown; subscription_updates?: string} | null | undefined): {
  state: 'unavailable' | 'unknown' | 'empty' | 'ready'
  rows: SubscriptionRow[]
  updates: 'unavailable' | 'unsupported' | 'supported' | 'unknown'
}
export function subscriptionUpdateNote(updates: 'unavailable' | 'unsupported' | 'supported' | 'unknown', state: 'unavailable' | 'unknown' | 'empty' | 'ready'): string
export type ChannelRow = {
  channel: string
  name: string
  enabled: boolean | null
  verified: string
  configured: boolean
  present: boolean
}
export function channelRows(payload: {available?: boolean; channels?: unknown} | null | undefined): {
  state: 'unavailable' | 'unknown' | 'ready'
  rows: ChannelRow[]
}
export function credentialEntry(): {
  connected: false
  acceptsSecret: false
  status: 'unknown'
  slots: {slot: string; label: string; status: 'unknown'}[]
}
export function qualityEvidence(hostManagement?: boolean): {state: 'linked' | 'unknown'; detail: string}
