export function hostState(value?: string): {label:string;color:string}
export function serviceState(value?: string): {label:string;color:string}
export function serviceCounts(services?: readonly {state:string}[]): {running:number;idle:number;abnormal:number}|null
export function capabilityLabel(value: string): string
export function diskView(disk?: {total_bytes:number;used_bytes:number;free_bytes:number}|null): {percent:number;free:string;total:string}|null
export function resourceCards(sample?: unknown): {
  observedAt: string | null
  localIp: string
  publicIp: string
  note: string
  cards: {label: string; value: string; percent: number | null; detail: string; failed: boolean}[]
}
