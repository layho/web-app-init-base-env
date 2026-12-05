export type ModuleRow = { id: string; version: string; sdk: number }
export function moduleRows(payload: unknown): { state: 'unknown' | 'empty' | 'ready'; rows: ModuleRow[] }
