export type SearchPage<Key extends string> = {key:Key;label:string}
export type SearchTask = {key?:string;source?:'issue'|'pr';number:number;title:string;owner?:string;pr_numbers?:number[];prs?:{number:number}[]}
export type SearchResult<Key extends string> = {kind:'page';key:Key;label:string}|{kind:'task';key:string;label:string;detail:string}
const normalized=(value:unknown)=>String(value??'').normalize('NFKC').trim().toLowerCase()
export function workspaceSearch<Key extends string>(query:string,pages:readonly SearchPage<Key>[],tasks:readonly SearchTask[]):SearchResult<Key>[] {
  const q=normalized(query)
  const exact=/^#?(\d+)$/.exec(q)
  const terms=q.split(/\s+/).filter(Boolean)
  const matches=(fields:unknown[])=>terms.every(term=>fields.some(field=>normalized(field).includes(term)))
  const pageResults:SearchResult<Key>[]=pages.filter(page=>!exact&&matches([page.label,page.key])).map(page=>({kind:'page',key:page.key,label:page.label}))
  if(!q)return pageResults.slice(0,12)
  const result:SearchResult<Key>[]=[]
  const seen=new Set<string>()
  for(const task of tasks){
    const key=task.key??(task.source==='pr'?'pr-':'issue-')+task.number
    if(seen.has(key))continue
    const numbers=[task.number,...(task.pr_numbers??[]),...(task.prs??[]).map(pr=>pr.number)]
    if(exact?!numbers.includes(Number(exact[1])):!matches([task.title,task.owner,key,...numbers.map(n=>'#'+n)]))continue
    seen.add(key)
    result.push({kind:'task',key,label:'#'+task.number+' '+task.title,detail:(task.source==='pr'?'独立 PR':'任务')+' · '+(task.owner||'未指定')})
    if(result.length===12)break
  }
  return [...pageResults,...result].slice(0,12)
}
