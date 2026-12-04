import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'

const server = await createServer({server:{middlewareMode:true,hmr:false},appType:'custom'})
after(()=>server.close())
const { LoginPage } = await server.ssrLoadModule('/src/LoginPage.tsx')
const markup = (props={}) => renderToStaticMarkup(createElement(LoginPage,{
  brand:'基座验收中心',busy:false,notice:null,onLogin:async()=>{},...props
}))

test('login uses supplied public brand and standard accessible credential controls',()=>{
  const html=markup({brand:'Office Panel'})
  assert.match(html,/登录您的Office Panel/)
  assert.match(html,/name="username"/)
  assert.match(html,/autoComplete="username"/i)
  assert.match(html,/autoComplete="current-password"/i)
  assert.match(html,/id="login-password"[^>]*type="password"/)
  assert.match(html,/aria-label="显示密码"/)
  assert.match(html,/class="login-submit" type="submit"/)
  assert.doesNotMatch(html,/https?:\/\//)
})

test('busy state prevents interaction and error message remains accessible',()=>{
  const html=markup({busy:true,notice:{type:'error',text:'账号或密码错误'}})
  assert.match(html,/aria-busy="true"/)
  assert.match(html,/class="login-submit" type="submit" disabled/)
  assert.match(html,/role="alert">账号或密码错误/)
})

test('blank brand falls back and arbitrary brand text is escaped',()=>{
  assert.match(markup({brand:'  '}),/基座工作台/)
  assert.match(markup({brand:'<script>alert(1)</script>'}),/&lt;script&gt;/)
  assert.doesNotMatch(markup({brand:'<script>alert(1)</script>'}),/<script>/)
})

test('frozen login visual retains actual authentication and no fake remember-session control',()=>{
  const html=markup()
  assert.match(html,/class="login-card-logo"/)
  assert.match(html,/欢迎回来/)
  assert.doesNotMatch(html,/记住会话|登录演示/)
})
