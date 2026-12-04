export type RuntimeIdentity = {version:string;running_sha:string}
export type VersionBoundGuide<T> = {identity:RuntimeIdentity;guide:T}
const valid=(identity:RuntimeIdentity)=>typeof identity.version==='string'&&identity.version.trim().length>0&&/^[0-9a-f]{40}$/i.test(identity.running_sha)
export async function readVersionBoundGuide<T>(readVersion:()=>Promise<RuntimeIdentity>,readGuide:()=>Promise<T|undefined|null>):Promise<VersionBoundGuide<T>>{
  const before=await readVersion()
  if(!valid(before))throw new Error('运行版本或 SHA 尚未核实，请稍后重试。')
  const guide=await readGuide()
  if(guide==null)throw new Error('当前运行应用未返回帮助内容。')
  const after=await readVersion()
  if(!valid(after)||before.version!==after.version||before.running_sha!==after.running_sha)throw new Error('读取帮助期间运行版本发生变化，请重新读取。')
  return {identity:after,guide}
}
