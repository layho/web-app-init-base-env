import { useRef, useState } from 'react'
import type { FormEvent, ReactNode } from 'react'
import './login-page.css'

type LoginValues = {username:string; password:string}
type LoginProps = {
  brand: string
  busy: boolean
  notice: {type:'success'|'error';text:string}|null
  onLogin: (values:LoginValues)=>Promise<void>
  themeControl?: ReactNode
}

export function LoginPage({brand,busy,notice,onLogin,themeControl}:LoginProps) {
  const [visible,setVisible]=useState(false)
  const [submitting,setSubmitting]=useState(false)
  const inFlight=useRef(false)
  const locked=busy||submitting
  const name=brand.trim()||'基座工作台'
  async function submit(event:FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if(inFlight.current||busy)return
    const values=new FormData(event.currentTarget)
    const username=String(values.get('username')??'')
    const password=String(values.get('password')??'')
    if(!username||!password)return
    inFlight.current=true
    setSubmitting(true)
    setVisible(false)
    try { await onLogin({username,password}) }
    finally { inFlight.current=false;setSubmitting(false) }
  }
  return <div className="foundation-login">
    <header className="login-header">
      <svg viewBox="0 0 32 32" aria-hidden="true"><path d="M16 2 29 9.5 29 23 16 30 3 23 3 9.5Z" fill="#4295ff" fillOpacity=".12" stroke="#4295ff" strokeWidth="1.5"/><path d="m3 9.5 13 7 13-7 M16 16.5V30 M9.5 6 22.5 13.3V20" fill="none" stroke="#4295ff" strokeWidth="1.5"/></svg>
      <strong>{name}</strong>
      <small>WORKSPACE</small>
      {themeControl&&<div className="login-theme" title="登录后的工作台主题偏好">{themeControl}</div>}
    </header>
    <main className="login-main">
      <section className="login-intro">
        <div className="login-eyebrow">UNIFIED WORKSPACE</div>
        <h1>让应用管理<br/>更简单。</h1>
        <p>统一入口，稳定运行，高效协作。</p>
        <svg className="login-art" viewBox="0 0 320 190" aria-hidden="true"><defs><pattern id="login-grid" width="20" height="20" patternUnits="userSpaceOnUse"><path d="M20 0H0V20" fill="none" stroke="#263d58" strokeWidth=".6" opacity=".5"/></pattern><linearGradient id="login-cube"><stop stopColor="#438bfa" stopOpacity=".28"/><stop offset="1" stopColor="#438bfa" stopOpacity=".02"/></linearGradient></defs><rect width="320" height="190" fill="url(#login-grid)"/><g fill="none" stroke="#38567b" strokeWidth=".7" opacity=".5"><path d="M40 140 160 76 280 140 160 190Z"/><path d="M53 146 160 82 267 146 160 187Z"/><path d="M66 152 160 88 254 152 160 184Z"/><path d="M79 158 160 94 241 158 160 181Z"/></g><path d="M160 26 225 62 160 100 95 62Z" fill="url(#login-cube)" stroke="#559dff" strokeWidth="1.5"/><path d="M95 62 160 100 160 163 95 126Z" fill="#285589" fillOpacity=".18" stroke="#478de5"/><path d="M225 62 160 100 160 163 225 126Z" fill="#203c61" fillOpacity=".55" stroke="#478de5"/><path d="M160 10 246 58 246 137 160 184 74 137 74 58Z" stroke="#4577b2" strokeDasharray="4 6" fill="none" opacity=".6"/><path d="M27 82H65L95 100M225 100 255 82H293M160 26V8" stroke="#4476b0" fill="none"/><g fill="#61a4ff"><circle cx="27" cy="82" r="3"/><circle cx="293" cy="82" r="3"/><circle cx="160" cy="8" r="3"/><circle cx="74" cy="137" r="3"/><circle cx="246" cy="137" r="3"/></g><path d="m136 63 24-13 24 13-24 14Z" fill="#4295ff" fillOpacity=".5" stroke="#7cb7ff"/></svg>
      </section>
      <section className="login-card" aria-labelledby="login-heading">
        <div className="login-card-logo" aria-hidden="true"><svg viewBox="0 0 32 32" fill="none" stroke="currentColor" strokeWidth="1.7"><path d="m16 4 12 6-12 6-12-6 12-6ZM4 16l12 6 12-6M4 22l12 6 12-6" strokeLinejoin="round" strokeLinecap="round"/></svg></div>
        <h2 id="login-heading">欢迎回来</h2>
        <p className="login-subtitle">登录您的{name}</p>
        <form onSubmit={submit} aria-busy={locked}>
          <label htmlFor="login-account">账号</label>
          <div className="login-field">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true"><circle cx="12" cy="8" r="4"/><path d="M4 21v-2a8 8 0 0 1 16 0v2"/></svg>
            <input id="login-account" name="username" autoComplete="username" placeholder="请输入账号" defaultValue="admin" required disabled={locked}/>
          </div>
          <label htmlFor="login-password">密码</label>
          <div className="login-field">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true"><rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/></svg>
            <input id="login-password" name="password" type={visible?'text':'password'} autoComplete="current-password" placeholder="请输入密码" required disabled={locked}/>
            <button type="button" className="login-eye" aria-label={visible?'隐藏密码':'显示密码'} aria-pressed={visible} disabled={locked} onClick={()=>setVisible(value=>!value)}>
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true"><path d="M2 12s4-7 10-7 10 7 10 7-4 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/>{visible&&<path d="M3 3l18 18"/>}</svg>
            </button>
          </div>
          <button className="login-submit" type="submit" disabled={locked}>{locked?'正在登录…':'登录工作台　→'}</button>
          {notice&&<div className={'login-notice '+notice.type} role={notice.type==='error'?'alert':'status'}>{notice.text}</div>}
        </form>
        <div className="login-hint"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true"><path d="M12 3l8 3v6c0 5-4 8-8 9-4-1-8-4-8-9V6z"/><path d="m8 12 3 3 5-6"/></svg>仅限授权用户访问</div>
      </section>
    </main>
    <footer className="login-footer">Powered by App Foundation</footer>
  </div>
}
