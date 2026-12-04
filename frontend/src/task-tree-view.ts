export const defaultWidths=[340,120,245,112,112,94,58] as const
export const minimumWidths=[225,90,160,100,100,86,54] as const
export const maximumWidth=800
export const widthsKey='foundation.taskTree.widths.v1'
export const expandedKey='foundation.taskTree.expanded.v1'
export function clampWidth(index:number,value:number):number {
  return Number.isFinite(value)?Math.max(minimumWidths[index]??72,Math.min(maximumWidth,Math.round(value))):defaultWidths[index]??100
}
export function parseWidths(value:unknown):number[]{
  return Array.isArray(value)&&value.length===defaultWidths.length?defaultWidths.map((_,i)=>typeof value[i]==='number'?clampWidth(i,value[i]):defaultWidths[i]):[...defaultWidths]
}
export function parseExpanded(value:unknown):string[]{
  return Array.isArray(value)?[...new Set(value.filter((x):x is string=>typeof x==='string'&&x.length<=250))].slice(0,2000):[]
}
// Title labels are not authoritative release assignments.
export function versionLabel(title:string):string{
  const match=/^\s*\[V(\d+\.\d+\.\d+)\]/i.exec(title)
  return match?'V'+match[1]:'未标注版本'
}
export function compareVersions(a:string,b:string):number{
  if(a===b)return 0
  if(a==='未标注版本')return 1
  if(b==='未标注版本')return -1
  const av=a.slice(1).split('.').map(Number),bv=b.slice(1).split('.').map(Number)
  return bv[0]-av[0]||bv[1]-av[1]||bv[2]-av[2]
}
export function candidateKey(head:unknown,base:unknown):string|null{
  return typeof head==='string'&&typeof base==='string'&&/^[0-9a-f]{40}$/i.test(head)&&/^[0-9a-f]{40}$/i.test(base)?head.toLowerCase()+':'+base.toLowerCase():null
}
export function taskIdentity(task:{key?:string;source?:'issue'|'pr';number:number}):string{
  return task.key??(task.source==='pr'?'pr-':'issue-')+task.number
}
// Search expansion is temporary: explicit collapse wins until the query changes.
export function visibleTreeExpansion(query:string,normal:string[]|null,search:string[]|null,roots:string[],all:string[]):string[]{
  return [...new Set(query.trim()?(search??all):(normal??roots))]
}
// A linked PR must never inherit its parent task's aggregate test result.
export function rowTestState(kind:string,taskState?:string|null,prState?:string|null):string|null{
  if(kind==='task')return taskState??null
  if(kind==='pr'||kind==='test')return prState??null
  return null
}
// Updating a filtered tree must not discard the expansion state of hidden branches.
export function mergeVisibleExpansion(previous:string[]|null,visible:string[],next:string[]):string[]{
  const shown=new Set(visible)
  return parseExpanded([...(previous??[]).filter(key=>!shown.has(key)),...next])
}
